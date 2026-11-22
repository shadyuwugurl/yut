"""V17 episodic memory inside SGLang: the manager.

SGLang computes the local attention and the recurrent layers; this module adds what a request
remembers.  Every decision is taken by the model directory's own HF V17 code (``host.py``): the
store and its index, the vote, the far context, the composition of state engrams, the event
records, the wake records and the sleep cycle.  What changes is where things run:

- EXTEND forwards are eager.  Pass 1 records the queries and the local log-sum-exp of the
  request's tokens and merges what the request has already recalled; the vote follows; when it
  recalls new events the engine runs the forward again (pass 2) from the recurrent states it had
  before pass 1, with the new events' engrams composed in and their keys and values merged.
- DECODE and TARGET_VERIFY forwards replay CUDA graphs, so ``merge`` is then tensor-only over
  static per-slot buffers and ``begin_forward`` prepares them eagerly before the replay.
- Prompt tokens are written as fixed-length events decided before the forward; the recurrent
  layers hand over the state each event leaves from zero (``take_span_states``), factored here
  on the device.  Store writes run on a background thread.
- When a prompt's decision is taken (``_end_prompt``), HF's wake records (reviews of what it
  recalled, a cue on what the request wrote) are applied by that thread too: no SQLite on the
  forward path.
- A sleeping thread (``sleep.py``) runs the core's ``sleep_cycle`` while no user request comes,
  through the server's own HTTP API.  Its store is an instance of its own on the same path (index
  on the CPU, no rows held) that only reads: every write it makes goes to the background writer
  thread, after the event writes and edits queued before it, so the store has one writer.  The
  forward path writes only the episodes it opens; SQLite's busy timeout (60 s, the core's)
  serialises those few transactions with the writer's.

Requests.  ``register_request(rid, input_ids, mm, writes)``: ``mm`` is None for text, else a
dict with ``positions`` [axes, n] (native rotary positions of the prompt), optionally ``kinds``
[n] (0 text, 1 image, 2 video) and either ``units`` ({1: [(tokens, sha256 hex)], 2: [...]}, one
entry per image or frame in prompt order), ``owners`` (the engine's names of the prompt's picture,
video and audio items: [(name bytes, [(first, last) token]...)], see _owned_units; 3 is an audio
kind) or the processor
tensors ``pixel_values``, ``image_grid_thw``, ``pixel_values_videos``, ``video_grid_thw``.  A prompt whose pictures
cannot be identified, a request without token ids and a request beyond ``max_slots`` run
without memory.  The sleep's requests are told apart by their rid (``sleep.py``): a listening
request (``V17_DREAM_LISTEN_<seqs>_<n>``) reads with HF's listening row and leaves its ballot in
``dream_ballots``; a speaking one (``V17_DREAM_SAY_<n>``) runs without memory.  Neither counts as
user activity (``note_request``), nor do the rids in ``quiet_rids`` (warm-up, health checks).

Engine requirements beyond the hook order of DESIGN.md: the manager is built before any CUDA
graph is captured; ``begin_forward`` runs on the stream of the forward it precedes; EXTEND-mode
``merge``, ``span_starts`` and ``take_span_states`` are called from eager code.
"""

from __future__ import annotations

import atexit
import collections
import contextlib
import json
import copy
import hashlib
import logging
import math
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Optional

import msgspec
import torch

# Relative: the manager's modules must import without the rest of SGLang (CPU tests).
from .backbones import AUDIO, IMAGE, TEXT, VIDEO, build_backbone
from .pooled_recall import grow_index_tensor, paged_key_votes, pooled_estimates
from .profile import Profile
from .step_merge import StepMerge
from .parts import (
    FLUSH_TIMEOUT,
    _Background,
    _LiveState,
    _Queued,
    _StepBuffers,
    _truncate_uncommitted_segments,
)
from .host import (
    Host,
    checkpoint_key_space,
    checkpoint_identity,
    checkpoint_keys,
    load_directory,
    storage_options,
)
from .host_memory import HostMemory, anonymous_rss
from .sleep import (
    DREAM_PREFIXES,
    DREAM_SAY_PREFIX,
    SLEEP_POLL,
    _Sleeper,
    _Watched,
    listened_events,
)

logger = logging.getLogger(__name__)

ENV_ENABLE = "SGLANG_V17_MEMORY"
ENV_HOME = "SGLANG_V17_MEMORY_HOME"
ENV_MAX_BUFFER_GB = "SGLANG_V17_MAX_BUFFER_GB"
ENV_TRACE = "SGLANG_V17_TRACE"
ENV_WRITE_QUEUE_GB = "SGLANG_V17_WRITE_QUEUE_GB"
ENV_INDEX_GB = "SGLANG_V17_INDEX_GB"
ENV_KV_CACHE_GB = "SGLANG_V17_KV_CACHE_GB"
ENV_SLEEP = "SGLANG_V17_SLEEP"
ENV_SLEEP_AFTER = "SGLANG_V17_SLEEP_AFTER"
# Arbitrary; the limit V13 shipped with.
DEFAULT_MAX_BUFFER_GB = 24.0
# Seconds without a user request before a sleep cycle starts (V17 design, section 9).
DEFAULT_SLEEP_AFTER = 600.0
# RAM the events waiting for the background writer may hold (bf16 keys and values and fp32 engrams:
# about 100 KB per prompt token of a 27B model). A request whose events would exceed it writes nothing
# more. Arbitrary; measured: an agent resending 100k-token prompts outruns the writer.
DEFAULT_WRITE_QUEUE_GB = 8.0
# Seconds between two reports of what the memory holds (index, queued writes, process RSS).
REPORT_INTERVAL = 600.0
# Seconds between two looks at torch's cached free device memory (release_cached_gb). Arbitrary.
RELEASE_INTERVAL = 60.0
# Growth of the largest prefill peak worth a log line. Arbitrary.
PEAK_STEP = 1 << 28
# Queries of a forward kept for the vote: the end of the prompt, where the question is.
VOTE_WINDOW = 1024
# Tokens of a prefill attended to the memory at once (HF reads prompts in chunks of this size);
# bounds the transient [kv_heads, groups * tokens, far tokens] score tensor.
QUERY_BLOCK = 512
# While decoding, the first vote comes after HF's RESELECT_TOKENS accepted tokens and each later
# one waits twice as long, up to this many: a vote reads the shortlisted events' stored keys
# (measured on a 27B model: 180 ms each, a seventh of the decode time at every 32 tokens).
DECODE_VOTE_MAX = 512
# Seconds a decode step may go without reading the store when this process wrote nothing.
REFRESH_INTERVAL = 0.5
# Seconds a request's episode match waits for the store writes queued before it; past it a
# request of the same conversation reads the memory and writes nothing. Long, because a request
# that gives up does not see what is still queued: measured, a 9.4k-token prompt of a 27B model
# took 90 s to store on a slow mount (12 s since the store's pages are large).
MATCH_WAIT = 120.0
# Bytes of span states (float32) a prefill keeps before factoring them: the recurrent layers of a
# short prompt are factored in one call instead of one each (measured on a 27B model: 4.3 ms
# a call, 48 layers, twice when the prompt is read again).
FACTOR_BYTES = 1 << 26
# Bytes of the copies the core's factor_state makes per call (the states scaled, 4 bytes an
# element, and in its FACTOR_DTYPE, 2): states are factored a few events at a time (each matrix on
# its own, so the result does not change). Measured on Qwen3.8-Flash-Next: one layer of a
# 6019-token chunk holds 151 MB of states.
FACTOR_CHUNK = 1 << 26
# Events per write transaction of the background writer. A request that opens an episode waits
# for the store's write lock: measured 0.16 s per event of a 27B model on a Docker Desktop mount.
WRITE_BATCH = 4
# Prompt tokens of the recent requests whose recurrent states a cached prefix may come from:
# twice what the engine's KV cache holds (set_kv_capacity), so that every prefix the engine can
# still reuse has its trail; this many until the engine says.
TRAIL_TOKENS = 1 << 22
# Position mark of the states a finished request leaves behind.
END_OF_REQUEST = 1 << 62
CAPTURE_PREFIX = "V17_CAPTURE_"
TRACE_BALLOT = 6  # votes a trace line shows, best first
# Listening requests' ballots kept for the sleeping thread to take: one at a time is asked for, so
# more are what requests the thread gave up on left behind. Arbitrary.
BALLOTS_KEPT = 64

# ===== Settings, background work, per-request and per-forward state =====


def _owned_units(kinds: list[int], owners: list, captures=None) -> dict:
    """{kind: [(tokens, sha256 hex)]} from the engine's names of a prompt's items: one unit per run
    of picture or video placeholder tokens within one span of one item (a picture, or a video
    frame; timestamps of text lie between frames), digested from the item's name and the run's
    number in the item."""
    owner_of: list = [None] * len(kinds)
    for index, (_, spans) in enumerate(owners):
        for first, last in spans:
            for position in range(max(int(first), 0), min(int(last) + 1, len(kinds))):
                owner_of[position] = (index, int(first))
    units: dict = {IMAGE: [], VIDEO: [], AUDIO: []}
    numbers = [0] * len(owners)
    start = 0
    for position in range(1, len(kinds) + 1):
        kind, owner = kinds[position - 1], owner_of[position - 1]
        if position < len(kinds) and (kinds[position], owner_of[position]) == (kind, owner):
            continue
        if kind != TEXT:
            if owner is None:
                raise ValueError("a picture's tokens lie in no multimodal item")
            name = bytes(owners[owner[0]][0]) + b":%d" % numbers[owner[0]]
            numbers[owner[0]] += 1
            digest = captures[owner[0]] if captures is not None else hashlib.sha256(name).hexdigest()
            units[kind].append((position - start, digest))
        start = position
    return units

class ManagerSettings(msgspec.Struct, frozen=True):
    enabled: bool = True
    memory_home: Optional[str] = None  # root of stores whose options name no path
    max_buffer_gb: float = DEFAULT_MAX_BUFFER_GB
    background: bool = True  # False: store writes run inline (tests)
    far_kernel: bool = True
    trace: bool = False  # log every vote and every reinstatement
    write_queue_gb: float = DEFAULT_WRITE_QUEUE_GB
    # device memory for index rows (None: the core's INDEX_DEVICE_BYTES)
    index_gb: Optional[float] = None
    # device memory for recently recalled events' decoded keys and values (None: KV_CACHE_BYTES)
    kv_cache_gb: Optional[float] = None
    # logits a vote scores at once (None: the core's VOTE_ELEMENTS)
    vote_elements: Optional[int] = None
    # free device memory torch may keep cached after a peak before it is handed back (None: kept)
    release_cached_gb: Optional[float] = None
    # a sleeping thread organises the store while no user request comes (with the option sleep),
    # once none has come for sleep_after seconds
    sleep: bool = True
    sleep_after: float = DEFAULT_SLEEP_AFTER

    @classmethod
    def from_environment(cls) -> ManagerSettings:
        return cls(
            enabled=_switch(ENV_ENABLE, True),
            memory_home=os.environ.get(ENV_HOME) or None,
            max_buffer_gb=float(
                os.environ.get(ENV_MAX_BUFFER_GB) or DEFAULT_MAX_BUFFER_GB
            ),
            trace=os.environ.get(ENV_TRACE, "0").strip().lower()
            in ("1", "true", "yes", "on"),
            write_queue_gb=float(
                os.environ.get(ENV_WRITE_QUEUE_GB) or DEFAULT_WRITE_QUEUE_GB
            ),
            index_gb=_float_or_none(ENV_INDEX_GB),
            kv_cache_gb=_float_or_none(ENV_KV_CACHE_GB),
            sleep=_switch(ENV_SLEEP, True),
            sleep_after=float(os.environ.get(ENV_SLEEP_AFTER) or DEFAULT_SLEEP_AFTER),
        )


def _float_or_none(name: str) -> Optional[float]:
    value = os.environ.get(name)
    return float(value) if value else None


def _switch(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value not in ("0", "false", "no", "off")


class _Parts(msgspec.Struct, eq=False):
    """What one request attends beyond its local context at one memory layer."""

    far: Any  # HF FarContext or None
    shifts: (
        tuple  # per KV head: how far the local context sits behind its native positions
    )


class _Decision(msgspec.Struct, eq=False, frozen=True):
    """A request's recall decision when its prompt ended, by event name, and the decay its
    recurrent states had read.  The prompt's wrapping queries (device tensors) are not kept:
    a request that takes the decision over votes without them."""

    recall: list
    votes: dict
    linked: dict  # recalled through a link, with their votes
    replaced: dict  # a superseded or merged winner -> the event in its place, or None
    ballot: dict
    bar: float
    elected_on: Optional[list]
    read_decay: Any  # [recurrent layers, heads] or None (the row wrote nothing)
    read_tokens: int


class _Trail(msgspec.Struct, eq=False):
    """What one request's recurrent states hold of the memory, by position: a later request
    that starts from a radix-cached prefix of it starts from those states."""

    items: list  # content of the request's prompt tokens
    view_key: str = ""
    marks: list = []  # (position, names of the events composed into the states up to it)
    decision: Optional[_Decision] = None  # set once the whole prompt has been read


class _Request(msgspec.Struct, eq=False):
    rid: str
    writes: bool
    source: dict = {}
    query: dict = {}
    view_key: str = ""
    view_revision: int = 0
    view_highest: int = 0
    user: bool = True  # not one of the sleep's requests, a warm-up or a health check
    # a listening request (the sleep's): the events (seqs) it excludes
    listen: Optional[frozenset] = None
    twin: bool = False  # another request reading the same prompt writes for it
    now_ns: int = 0
    ids: list = []  # prompt token ids as the engine gave them
    stored: list = []  # the ids the store keeps (placeholder ids inside pictures)
    heard: list = []  # the ids a vote sees (-1 inside pictures)
    kinds: list = []
    runs: list = []
    digests: list = []
    items: list = []  # content of each prompt token (HF CallInputs.items)
    content_key: bytes = b""
    native: Any = None  # [axes, prompt] native rotary positions (CPU, long)
    delta: int = 0  # generated token i sits at native position i + delta
    lowest: int = 0  # lowest native position of the first axis
    memoryless: bool = False
    released: bool = False
    cache: Any = None  # HF EpisodicCache holding the request's RowMemory
    reader: Any = (
        None  # RowMemory at position 0: every event of the own episode is local
    )
    pool_index: int = -1
    slot: int = -1
    done: int = 0  # tokens processed and accepted so far
    written_upto: int = 0  # prompt tokens below this were written or passed over
    prompt_done: bool = False
    parts: dict = {}  # layer -> _Parts
    slot_parts: dict = {}  # layer -> the _Parts the slot's static buffers hold
    slot_dirty: bool = True
    step_row: int = -1  # batch row, token count and serial of the request's last step
    step_tokens: int = 0
    step_serial: int = -1
    pending: int = 0  # accepted tokens waiting in the slot's observation window
    pending_from: int = 0  # position of the first of them
    unvoted: int = 0  # tokens accepted since the last vote
    vote_every: int = 0  # accepted tokens the next decode-time vote waits for
    trail: Optional[_Trail] = None
    adopted: list = []  # names of the events a cached prefix's states already held

    @property
    def prompt_len(self) -> int:
        return len(self.ids)

    @property
    def row(self):
        return self.cache.rows[0]


class _Row(msgspec.Struct, eq=False):
    """One request's part of an EXTEND forward."""

    request: Optional[_Request]
    offset: int  # first token of the row among the forward's tokens
    start: int  # episode index of that token (the cached prefix length)
    end: int
    prompt: bool = False  # the row reads prompt tokens: its vote is due after the pass
    write_low: int = (
        0  # episode indices [write_low, write_high) are written by this forward
    )
    write_high: int = 0
    cuts: list = []  # lengths of the events they form
    first_event: int = (
        0  # index of the row's first event among the forward's event spans
    )
    kv: dict = {}  # layer -> (keys after rotary, values) [n, KV, d] of the written tokens
    heard: bool = False  # the pass's tokens were counted towards the next vote
    held: Any = None  # (events, names) composed into the request's states when the snapshot was taken


class _Plan(msgspec.Struct, eq=False):
    """One EXTEND forward."""

    rows: list
    total: int
    recalls: bool  # the store holds events: queries are recorded and votes taken
    pass_index: int = 1
    voted: bool = False
    snapshot: Any = None
    span_bounds: Any = None  # int32 [spans + 1] on the device, or None: no engrams
    event_spans: Any = None  # int64 [events] on the device: the spans that are events
    engrams: dict = {}  # recurrent layer -> (left, right, log decay) of the event spans
    unfactored: list = []  # (recurrent layer, states, log decay) of the event spans, not factored yet
    unfactored_bytes: int = 0


def _record_bytes(record) -> int:
    """RAM an event record holds until it is stored."""
    tensors = list(record.keys.values()) + list(record.values.values())
    if record.state is not None:
        tensors += [record.state.left, record.state.right, record.state.decay]
    return sum(tensor.numel() * tensor.element_size() for tensor in tensors)


def _process_rss() -> int:
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def forget_file_pages(paths) -> None:
    """Let the kernel drop the cached pages of files read once (the weights): in a virtual machine
    the page cache is memory the host lends it, and a checkpoint is tens of gigabytes."""
    if not hasattr(os, "posix_fadvise"):
        return
    for path in paths:
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass
        finally:
            os.close(descriptor)


def _port_runtime(module, manager: V17MemoryManager):
    # A mounted checkpoint can predate the fix for index eviction outside inference mode.
    module._grown = grow_index_tensor

    class PortRuntime(module.MemoryRuntime):
        """HF's MemoryRuntime; only where a value comes from changes, not what it is."""

        def _v16_open_input(self, content, writes, now_ns, group):
            return super()._v16_open_input(content, writes and manager._opening_writes, now_ns, group)

        def _store(self, cache, records) -> None:
            manager._enqueue(cache, records)

        def _engram(self, row, count):
            return manager._closing_engram

        def _noticeable(self, row, candidates):
            with manager._profile.section("vote: bound"):
                return super()._noticeable(row, candidates)

        def _estimates(self, row, events):
            return pooled_estimates(self, row, events, module.ESTIMATE_TOKENS,
                                    module.SUMMARY_SLOTS, module.VOTE_ELEMENTS)

        def _shortlist(self, row, events):
            with manager._profile.section("vote: shortlist"):
                return super()._shortlist(row, events)

        def _votes(self, row, events):
            with manager._profile.section("vote: keys"):
                if events.numel() > module.SHORTLIST_EVENTS:
                    return paged_key_votes(self, row, events, module.vote_masses,
                                           module.VOTE_QUERIES, module.VOTE_ELEMENTS)
                return super()._votes(row, events)

    return PortRuntime


# ===== The manager =====


class V17MemoryManager:
    """See the module docstring and DESIGN.md section 4."""

    def __init__(
        self,
        *,
        info,
        model_path,
        engine,
        device,
        max_slots,
        tokens_per_slot,
        max_rows: Optional[int] = None,
        settings: Optional[ManagerSettings] = None,
        clock=None,
        quiet_rids: tuple = (),
    ):
        self.info = info
        self.engine = engine
        self.device = torch.device(device)
        self.max_slots = int(max_slots)
        self.tokens_per_slot = int(tokens_per_slot)
        # Rows a decoding step can have: rows beyond the slots read nothing, the others still do.
        self.max_rows = max(int(max_rows or 0), self.max_slots)
        self.settings = (
            settings if settings is not None else ManagerSettings.from_environment()
        )
        self.enabled = self.settings.enabled
        self.memory_layer_ids: tuple[int, ...] = ()
        self.recurrent_layer_ids: tuple[int, ...] = ()
        self._lock = threading.RLock()
        self._requests: dict[str, _Request] = {}
        self._released: list[
            _Request
        ] = []  # finished requests, closed on the forward path
        self._plan: Optional[_Plan] = None
        self._warned: set[str] = set()
        self._profile = Profile(self.device)
        self._extend_mark = 0.0
        self._release_checked = 0.0
        self._peak_base: Optional[int] = None
        self._peak_logged = 0
        # user activity: the user requests in flight, how many have arrived, when the last one
        # arrived or ended (time.monotonic); rids with these prefixes are no user's
        self._quiet_rids = (*DREAM_PREFIXES, CAPTURE_PREFIX, *quiet_rids)
        self._capture_wakeup = threading.Event()
        self._capture_stop = threading.Event()
        self._capture_thread = None
        self._opening_writes = True
        self._activity = threading.Lock()
        self._users: set[str] = set()
        self._arrivals = 0
        self._active_at = time.monotonic()
        # listening requests' ballots (HF Ballot, None for one that read no memory) by rid
        self.dream_ballots: collections.OrderedDict = collections.OrderedDict()
        self._ballot_ready = threading.Condition()
        self.sleeper: Optional[_Sleeper] = None
        self.sleeps = False
        if not self.enabled:
            logger.info("V17 memory: disabled (%s=0)", ENV_ENABLE)
            return
        self._build_runtime(str(model_path), clock)
        self.sleeps = self.settings.sleep and self.options["sleep"]
        self._build_writer()
        with torch.inference_mode(False):
            self._allocate()
            kernels = self.settings.far_kernel and self._step.enable_kernels()
        atexit.register(self._flush_at_exit)
        logger.info(
            "V17 memory: %s, store %s, memory layers %s, recurrent layers %s, %d slots for "
            "%d rows (far %d tokens, %.2f GiB static), step merge by %s, sleep %s",
            self.directory.package,
            self.rt.store.path,
            self.memory_layer_ids,
            self.recurrent_layer_ids,
            self.max_slots,
            self.max_rows,
            self._far_len,
            self._buffers.nbytes() / 2**30,
            "Triton kernels" if kernels else "torch ops",
            f"after {self.settings.sleep_after:g} s idle" if self.sleeps else "off",
        )

    # ----- construction -----

    def _build_runtime(self, model_path: str, clock) -> None:
        directory = load_directory(model_path)
        self.directory, self.mod = directory, directory.module
        # The core's budgets are module constants it reads when it uses them.
        limits = (
            ("INDEX_DEVICE_BYTES", self.settings.index_gb),
            ("KV_CACHE_BYTES", self.settings.kv_cache_gb),
        )
        for name, gib in limits:
            if gib is not None:
                setattr(self.mod, name, int(gib * 2**30))
        if self.settings.vote_elements is not None:
            self.mod.VOTE_ELEMENTS = int(self.settings.vote_elements)
        backbone = build_backbone(
            directory=directory, engine=self.engine, device=self.device
        )
        self.backbone = backbone
        key_space = checkpoint_key_space(
            model_path, backbone.language_parameters(checkpoint_keys(model_path))
        )
        options = storage_options(
            directory.options,
            package=directory.package,
            key_space=checkpoint_identity(directory, key_space),
            home=self.settings.memory_home,
        )
        self.dtype = self.engine.model_dtype
        self.host = Host(
            directory=directory,
            options=options,
            rotary_emb=backbone.rotary_embedding(),
            key_space=key_space,
            device=self.device,
            clock=clock,
            live_state=self._live_state,
        )
        with torch.inference_mode(False):
            self.rt = _port_runtime(self.mod, self)(self.host)
        _truncate_uncommitted_segments(self.rt.store)
        with self.rt.store._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS v17_pending_responses("
                       "rid TEXT PRIMARY KEY,parent_episode INTEGER NOT NULL,tokens BLOB NOT NULL,scene TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS v17_completed_responses("
                       "rid TEXT PRIMARY KEY,token_hash BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS v17_served_requests("
                       "rid TEXT PRIMARY KEY,episode INTEGER NOT NULL,scene TEXT)")
            db.execute("CREATE TRIGGER IF NOT EXISTS v17_cancel_capture AFTER UPDATE OF deleted_ns ON events "
                       "WHEN NEW.deleted_ns IS NOT NULL BEGIN DELETE FROM v17_pending_responses "
                       "WHERE parent_episode=NEW.episode OR rid IN "
                       "(SELECT request_id FROM episode_requests WHERE episode=NEW.episode); END")
        if self._profile.enabled:
            self._time_store_reads(self.rt.store)
        self._read_layout()

    def _time_store_reads(self, store) -> None:
        """Profiling only: the store's segment reads and its slower calls become sections of
        their own."""
        read, profile = store._read, self._profile

        def timed(segment: int, offset: int, size: int):
            with profile.section("store: read"):
                data = read(segment, offset, size)
            profile.count("store: bytes read", size)
            return data

        store._read = timed
        for name, section in (
            ("match_prefix", "open: match"),
            ("create_episode", "open: create"),
            ("share_prefix", "open: share"),
        ):
            setattr(store, name, profile.timed(section, getattr(store, name)))

    def _read_layout(self) -> None:
        rt = self.rt
        self.options = rt.options
        self.layers = tuple(rt.layers)
        self.memory_layer_ids = self.layers
        self._layer_slot = {layer: index for index, layer in enumerate(self.layers)}
        self.kv_heads, self.groups, self.head_dim = rt.kv_heads, rt.groups, rt.head_dim
        self.heads = self.kv_heads * self.groups
        self.axes = rt.axes
        self.scale = self.head_dim**-0.5
        self._decode_votes = bool(self.options["recall_while_decoding"])
        self._rereads = int(self.mod.REREADS)
        self._queued: list[_Queued] = []
        self._queued_bytes = 0
        # the first forward (the warm-up) reports
        self._reported_at = time.monotonic() - REPORT_INTERVAL
        self.state_rank = self.options["state_rank"]
        self.recurrent_layer_ids = tuple(rt.recurrent.layers) if rt.reinstate else ()
        half = rt.rotary.first.numel()
        paired = torch.equal(rt.rotary.first, torch.arange(half)) and torch.equal(
            rt.rotary.second, torch.arange(half, 2 * half)
        )
        if not paired:
            raise ValueError(
                "V17 memory: the static merge turns dimension i with i + half inside the "
                "leading rotary dimensions; this backbone's rotary layout is different"
            )
        self._half = half
        # Votes compare on the dimensions the rotary leaves alone when those are at least half
        # of the head; otherwise HF turns the queries itself and needs them before rotary.
        self._unrotate_votes = rt.plain is None
        self._probe = torch.zeros(0, dtype=self.dtype, device=self.device)
        self._first_index = torch.zeros(1, dtype=torch.long)
        self._trig: collections.OrderedDict = collections.OrderedDict()
        self._by_cache: dict[int, _Request] = {}
        self._trails: collections.deque = collections.deque()
        self._trail_tokens, self._trail_budget = 0, TRAIL_TOKENS
        self._open_writers: dict[bytes, _Request] = {}
        self._closing_engram = None
        self._recalls = False
        self._refreshed_at, self._refresh_seen = 0.0, -1
        self._writer_epoch = 0
        self._step_serial = 0
        self._step_ids: Optional[torch.Tensor] = None

    def _build_writer(self) -> None:
        rt = self.rt

        class WriteOnlyStore(self.mod.EpisodicStore):
            """A second connection to the store for the background thread; it keeps no index."""

            def refresh(self) -> None:
                return None

        layout = dict(
            layers=list(self.layers),
            kv_heads=self.kv_heads,
            head_dim=self.head_dim,
            position_axes=self.axes,
        )
        if rt.recurrent is not None:
            layout["recurrent"] = dict(
                layers=list(rt.recurrent.layers),
                heads=rt.recurrent.heads,
                key_dim=rt.recurrent.key_dim,
                value_dim=rt.recurrent.value_dim,
            )
        self._layout = layout
        self._writer = WriteOnlyStore(
            rt.options,
            layout,
            rt.rotary,
            self.host.memory_key_space(),
            rt.store.path,
            "cpu",
        )
        _truncate_uncommitted_segments(self._writer)
        # what a write, a maintenance pass or a fit freed goes back to the system, not to the heap
        self._heap = HostMemory()
        self._background = _Background(
            self.settings.background, "v17-memory-writer", after=self._heap.release
        )

    def _allocate(self) -> None:
        self._far_len = -(-self.options["memory_tokens"] // 64) * 64
        self._window = self.mod.RESELECT_TOKENS + self.tokens_per_slot
        M, S, R = len(self.layers), self.max_slots, self.max_rows
        KV, d = self.kv_heads, self.head_dim
        item = torch.empty(0, dtype=self.dtype).element_size()
        per_slot = M * KV * self._far_len * (2 * d * item + 4)
        per_slot += M * self._window * self.heads * (d * item + 4)
        per_row = M * self.tokens_per_slot * self.heads * (d * item + 4)
        needed = (per_slot * S + per_row * R) / 2**30
        if needed > self.settings.max_buffer_gb:
            raise ValueError(
                f"V17 memory: static buffers for max_slots={S} need {needed:.1f} GiB "
                f"({per_slot / 2**20:.0f} MiB per slot), above {ENV_MAX_BUFFER_GB}="
                f"{self.settings.max_buffer_gb:g}. Lower the number of running requests or "
                "memory_tokens, or raise the limit"
            )
        self._buffers = _StepBuffers(
            layers=M,
            slots=S,
            rows=R,
            kv_heads=KV,
            heads=self.heads,
            head_dim=d,
            half=self._half,
            far_len=self._far_len,
            tokens=self.tokens_per_slot,
            window=self._window,
            dtype=self.dtype,
            device=self.device,
        )
        self._free_slots = list(range(S - 1, -1, -1))
        self._row_slots = [0] * R  # host copies of row_slot and row_on
        self._row_on = [False] * R
        self._slot_on = [False] * S
        self._step = StepMerge(
            buffers=self._buffers,
            kv_heads=KV,
            groups=self.groups,
            head_dim=d,
            half=self._half,
            far_cap=self._far_len,
            tokens=self.tokens_per_slot,
            rows=R,
            scale=self.scale,
            dtype=self.dtype,
            device=self.device,
            merge_attention=self.mod.merge_attention,
            attend_with_lse=self.mod.attend_with_lse,
        )

    # ----- public helpers -----

    def flush(self, timeout: Optional[float] = None) -> bool:
        """Wait until the background thread has written everything queued."""
        if not self.enabled:
            return True
        return self._background.flush(timeout)

    def close(self) -> None:
        self._capture_stop.set()
        self._capture_wakeup.set()
        if self.sleeper is not None:
            self.sleeper.stop()
        if self.enabled:
            self._background.flush(FLUSH_TIMEOUT)
            self._background.close()

    def _flush_at_exit(self) -> None:
        # The writer is a daemon thread: queued writes are finished before the exit.
        self._background.flush(FLUSH_TIMEOUT)

    def trace(self, rid: str) -> Optional[dict]:
        """HF's memory_trace entry of a request, and the events it recalls."""
        with self._lock:
            st = self._requests.get(rid)
        if st is None or st.cache is None:
            return None
        row = st.row
        return dict(
            self.rt.trace(row), recall=list(row.recall), write_from=row.write_from
        )

    def _trace_vote(self, st: _Request, phase: str) -> None:
        """SGLANG_V17_TRACE: what the request recalls after a vote, and the best of the ballot
        (events by the end of their names)."""
        if not self.settings.trace:
            return
        hf, names = st.row, self.rt.store.index.names
        ballot = sorted(hf.ballot.items(), key=lambda item: -item[1])[:TRACE_BALLOT]
        floor = self.options["recall_floor"] * len(self.layers) * self.kv_heads
        floor = max(floor, hf.bar)
        logger.info(
            "V17 trace: %s %s: recalls %s (linked %s); floor %.3f; ballot %s",
            st.rid[:8],
            phase,
            [names[event][-8:] for event in hf.recall],
            [names[event][-8:] for event in hf.linked if event in hf.recall],
            floor,
            [(names[event][-8:], round(vote, 3)) for event, vote in ballot],
        )

    def _trace_states(self, st: _Request, pass_index: int) -> None:
        if self.settings.trace and st.row.reinstated_names:
            logger.info(
                "V17 trace: %s pass %d: recurrent states hold %s",
                st.rid[:8],
                pass_index,
                [name[-8:] for name in st.row.reinstated_names],
            )

    def _report_memory(self) -> None:
        """Log what the memory holds: what grows with the store stays on disk, so these stay level."""
        self._reported_at = time.monotonic()
        store = self.rt.store
        held = store.index.held_bytes()
        capacity, payloads = held["capacity"], held["payloads"]
        logger.info(
            "V17 memory: store %d events, %d payloads, %d links; index holds %d rows of %s "
            "(%.2f GiB on the device) and %.2f GiB for every event; read caches "
            "%.2f GiB of decoded keys, %.2f GiB of stored bytes, %d state engrams; %.2f GiB of "
            "writes queued; process RSS %.1f GiB (%.1f GiB of it the process's own, the rest "
            "shared memory and files)",
            store.index.size,
            payloads,
            held["links"],
            held["rows"],
            "any number" if capacity is None else capacity,
            held["device"] / 2**30,
            held["per_event"] / 2**30,
            store.kv_cache_bytes / 2**30,
            store.raw_cache_bytes / 2**30,
            len(store.state_cache),
            self._queued_bytes / 2**30,
            _process_rss() / 2**30,
            anonymous_rss() / 2**30,
        )
        if capacity is None:
            return
        if payloads > capacity:
            self._warn_once(
                "index-over-budget",
                f"V17 memory: the store has {payloads} payloads and the index holds at most "
                f"{capacity}: votes read the rest back from the store (seconds a vote from a "
                f"hard disk). Raise {ENV_INDEX_GB} (the rows take "
                f"{held['device'] / 2**30:.2f} GiB of device memory now).",
            )
        elif payloads > 0.8 * capacity:
            self._warn_once(
                "index-near-budget",
                f"V17 memory: the store's {payloads} payloads fill "
                f"{100 * payloads / capacity:.0f}% of the index's {capacity} rows; beyond "
                f"them votes read from the store. Raise {ENV_INDEX_GB}, or restart where the "
                "engine sizes the index to the store at start-up.",
            )

    def _release_cached(self) -> None:
        """Hand torch's cached free device memory back once it exceeds release_cached_gb: the
        peak of a long prefill or of a fit otherwise stays with the process."""
        limit, now = self.settings.release_cached_gb, time.monotonic()
        if limit is None or self.device.type != "cuda":
            return
        if now - self._release_checked < RELEASE_INTERVAL:
            return
        self._release_checked = now
        cached = torch.cuda.memory_reserved(self.device) - torch.cuda.memory_allocated(
            self.device
        )
        if cached > limit * 2**30:
            torch.cuda.empty_cache()

    def fit_index(self, headroom: int) -> None:
        """Hold index rows for the store's payloads and `headroom` more, within the budget the
        index was opened with: an engine that reserves the rows at start-up asks for this, so a
        small store does not reserve the whole budget.  A core without row budgets is left."""
        index = self.rt.store.index
        if index.row_capacity is None:
            return
        wanted = max(self.mod.INDEX_BLOCK, len(index.by_payload) + headroom)
        index.row_capacity = min(index.row_capacity, wanted)

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(message)

    # ----- sleep -----

    def start_sleeping(
        self, dreamer, *, after: Optional[float] = None, poll: float = SLEEP_POLL
    ) -> Optional[_Sleeper]:
        """Start the sleeping thread with `dreamer` (the core's Dreamer and ``ready()``, whether
        the server answers); nothing when the settings or the directory's option turn sleep off."""
        if not self.sleeps or self.sleeper is not None:
            return self.sleeper
        self.sleeper = _Sleeper(
            manager=self,
            dreamer=dreamer,
            after=self.settings.sleep_after if after is None else after,
            poll=poll,
        )
        return self.sleeper

    def open_sleep_store(self):
        """The sleeping thread's own store on the same path (index on the CPU, no rows held): it
        reads, and its writes run on the writer thread (`_on_writer`)."""
        manager, writer = self, self._writer

        class SleepStore(self.mod.EpisodicStore):
            def edit(self, edits) -> None:
                if edits:
                    manager._on_writer(lambda: writer.edit(list(edits)))
                self.refresh()

            def begin_sleep(self, now_ns: int) -> int:
                return manager._on_writer(lambda: writer.begin_sleep(now_ns))

            def end_sleep(self, cycle: int, now_ns: int, report: dict) -> None:
                manager._on_writer(lambda: writer.end_sleep(cycle, now_ns, report))

        rt = self.rt
        return SleepStore(
            rt.options,
            self._layout,
            rt.rotary,
            self.host.memory_key_space(),
            rt.store.path,
            "cpu",
            hold_rows=False,
        )

    def sleep_now(self, dreamer, store):
        """One sleep cycle of the core on `store` (open_sleep_store), stopped where a user's
        request arrives; logs and returns its report."""
        mark = self._activity_mark()
        watched = _Watched(dreamer, lambda: self._awake_since(mark))
        report = self.mod.sleep_cycle(self.rt, watched, store=store)
        facts = ", ".join(
            f"{name.replace('_', ' ')} {value}"
            for name, value in vars(report).items()
            if name not in ("cycle", "seconds", "interrupted")
        )
        logger.info(
            "V17 sleep: cycle %d %s after %.1f s: %s",
            report.cycle,
            "interrupted" if report.interrupted else "finished",
            report.seconds,
            facts,
        )
        return report

    def _on_writer(self, work: Callable[[], Any]) -> Any:
        """Run `work` on the writer thread, behind everything queued before it, and return what
        it returns (raise what it raises)."""
        done, outcome = threading.Event(), {}

        def job() -> None:
            try:
                outcome["value"] = work()
                self._writer_epoch += 1
            except BaseException as error:  # handed to the waiting thread
                outcome["error"] = error
            finally:
                done.set()

        self._background.submit(job)
        done.wait()
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    # ----- scheduler thread -----

    def start_reply_capture(self, send):
        """Resume durable accepted outputs by submitting their token IDs to this serving engine."""
        if not self.enabled or self.options["write_policy"] != "all" or self._capture_thread is not None:
            return
        def run():
            bank = self.rt.store
            while not self._capture_stop.is_set():
                self._capture_wakeup.clear()
                with bank.lock:
                    pending = bank.connection.execute(
                        "SELECT rid,tokens FROM v17_pending_responses ORDER BY rowid LIMIT 1").fetchone()
                if pending is None:
                    self._capture_wakeup.wait(5)
                    continue
                rid, raw = pending
                ids = self.mod._int_list(raw)
                try:
                    send(rid, ids)
                    self._on_writer(lambda: None)
                    with bank._transaction() as db:
                        rows = db.execute(
                            "SELECT p.tokens FROM episode_requests x JOIN events e ON e.episode=x.episode "
                            "JOIN payloads p ON p.id=e.payload WHERE x.request_id=? AND e.deleted_ns IS NULL "
                            "ORDER BY e.start", (rid,))
                        actual = [v for (data,) in rows for v in self.mod._int_list(data)]
                        if actual != ids:
                            raise RuntimeError("the accepted response has not finished committing")
                        db.execute("INSERT OR IGNORE INTO v17_completed_responses VALUES(?,?)",
                                   (rid, hashlib.sha256(raw).digest()))
                        db.execute("DELETE FROM v17_pending_responses WHERE rid=?", (rid,))
                except Exception:
                    if not self._capture_stop.is_set():
                        logger.exception("V17 accepted response %s awaits replay", rid)
                    self._capture_stop.wait(5)
        self._capture_thread = threading.Thread(target=run, name="v17-response-capture", daemon=True)
        self._capture_thread.start()

    def register_request(self, rid, input_ids, mm, writes, *, source=None, query=None, snapshot_revision=None):
        if not self.enabled:
            return
        rid = str(rid)
        if rid.startswith(DREAM_SAY_PREFIX):
            st = _Request(rid=rid, writes=False, user=False, memoryless=True)
        else:
            st = self._new_request(rid, input_ids, mm, bool(writes))
            st.source = dict(source or {})
            st.query = dict(query or {})
            from .control import validate_options
            validate_options(st.source, st.query)
            if rid.startswith(CAPTURE_PREFIX):
                with self.rt.store.lock:
                    item = self.rt.store.connection.execute(
                        "SELECT parent_episode,tokens,scene FROM v17_pending_responses WHERE rid=?", (rid,)).fetchone()
                if item is None or self.mod._int_list(item[1]) != st.ids:
                    raise ValueError("V17 response capture does not match an accepted generation")
                st.source = dict(role="assistant", kind="accepted_response", parent_episode=item[0],
                                 request_id=rid, scene=item[2])
            elif st.source.get("continue_episode") is None:
                st.source.setdefault("request_id", rid)
            st.user = not rid.startswith(self._quiet_rids)
            st.listen = listened_events(rid)
        if not st.memoryless:
            with self.rt.store._transaction("DEFERRED") as db:
                current = self.rt.store._rev(db)
                admission = current if snapshot_revision is None else snapshot_revision
                st.view_revision = st.query.get("as_of_revision")
                if st.view_revision is None:
                    st.view_revision = admission
                if (type(admission) is not int or not 0 <= admission <= current
                        or type(st.view_revision) is not int or not 0 <= st.view_revision <= admission):
                    raise ValueError("V17 requested an unavailable memory snapshot")
                cutoff = db.execute("SELECT COALESCE(MAX(event),0) FROM occurrence_versions WHERE revision<=?",
                                    (st.view_revision,)).fetchone()
                st.view_highest = cutoff[0]
                previous = db.execute("SELECT episode FROM v17_served_requests WHERE rid=?", (st.rid,)).fetchone()
            st.view_key = hashlib.sha256(self.mod._json([
                admission, st.view_revision, st.query, sorted(st.listen or ()),
                st.source.get("continue_episode"), previous[0] if previous else None,
            ]).encode()).hexdigest()
        with self._lock:
            old = self._requests.get(st.rid)
            if old is not None:
                old.released = True
                self._released.append(old)
            self._requests[st.rid] = st
        return st.view_key

    def release(self, rid, accepted_ids=None) -> None:
        if not self.enabled:
            return
        with self._lock:
            st = self._requests.pop(str(rid), None)
            if st is not None:
                st.released = True
                self._released.append(st)
        if (st is not None and st.user and st.writes and st.cache is not None
                and st.row.episode is not None and accepted_ids is not None and len(accepted_ids)
                and self.options["write_policy"] == "all"):
            self.enqueue_accepted(st.rid, accepted_ids, parent=st.row.episode, scene=st.source.get("scene"))
        if st is not None and st.listen is not None and not st.prompt_done:
            # it read no memory: its listener need not wait
            self._put_ballot(st.rid, None)

    def enqueue_accepted(self, rid, ids, *, parent=None, scene=None, branch=None):
        """Persist a final-generation receipt even after the scheduler returned its cache slot."""
        if not self.enabled or self.options["write_policy"] != "all" or not len(ids):
            return
        rid = str(rid)
        if rid.startswith(self._quiet_rids):
            return
        if branch is not None and (type(branch) is not int or branch < 0):
            raise ValueError("response branch must be a nonnegative integer")
        raw = self.mod._int_bytes(list(ids))
        def commit():
            with self._writer._transaction() as db:
                episode, scene_name = parent, scene
                if episode is None:
                    entry = db.execute("SELECT episode,scene FROM v17_served_requests WHERE rid=?", (rid,)).fetchone()
                    if entry is None:
                        raise ValueError("accepted tokens have no committed V17 request")
                    episode, scene_name = entry
                capture = CAPTURE_PREFIX + hashlib.sha256(self.mod._json([rid, branch]).encode()).hexdigest()
                completed = db.execute("SELECT token_hash FROM v17_completed_responses WHERE rid=?",
                                       (capture,)).fetchone()
                if completed:
                    if completed[0] != hashlib.sha256(raw).digest():
                        raise ValueError("V17 request retry has a different accepted response")
                    return
                previous = db.execute("SELECT tokens FROM v17_pending_responses WHERE rid=?", (capture,)).fetchone()
                if previous is not None and previous[0] != raw:
                    raise ValueError("V17 request retry has a different accepted response")
                db.execute("INSERT OR IGNORE INTO v17_pending_responses VALUES(?,?,?,?)",
                           (capture, episode, raw, scene_name))
        self._on_writer(commit)
        self._capture_wakeup.set()

    def note_request(self, rid, live: bool) -> None:
        """A request arrived (live) or ended: user activity, which the sleep waits out and stops
        for.  The sleep's own requests and the quiet rids (warm-up, health checks) are none."""
        rid = str(rid)
        if rid.startswith(self._quiet_rids):
            return
        with self._activity:
            if live and rid not in self._users:
                self._users.add(rid)
                self._arrivals += 1
            elif not live:
                self._users.discard(rid)
            self._active_at = time.monotonic()

    def idle_seconds(self) -> float:
        """Seconds since a user request last arrived or ended; 0 while one is in flight."""
        with self._activity:
            return 0.0 if self._users else time.monotonic() - self._active_at

    def _activity_mark(self) -> int:
        with self._activity:
            return self._arrivals

    def _awake_since(self, mark: int) -> bool:
        """Whether a user request is in flight or arrived after `mark` (_activity_mark)."""
        with self._activity:
            return bool(self._users) or self._arrivals != mark

    def _new_request(self, rid: str, input_ids, mm, writes: bool) -> _Request:
        if input_ids is None or len(input_ids) == 0:
            embeds = mm.get("embeds") if mm else None
            if embeds is None:
                raise ValueError("it has no token ids")
            input_ids, mm = self._embedded(embeds)
        ids = [int(token) for token in torch.as_tensor(input_ids).reshape(-1).tolist()]
        count = len(ids)
        kinds = self.backbone.token_kinds(ids, mm)
        runs, digests = self._vision_runs(kinds, mm)
        native = self._prompt_positions(count, mm)
        stored = self.backbone.stored_tokens(ids, kinds)
        inputs = self.mod.CallInputs(
            torch.empty(1, count, 0),
            torch.ones(1, count, dtype=torch.bool),
            torch.tensor([stored], dtype=torch.long),
            [native],
            [kinds],
            [runs],
            [digests],
        )
        clock = self.host.memory_clock or self.mod.SystemClock()
        return _Request(
            rid=rid,
            writes=writes,
            now_ns=clock.now_ns(),
            ids=ids,
            stored=stored,
            heard=[token if kind == TEXT else -1 for token, kind in zip(stored, kinds)],
            kinds=kinds,
            runs=runs,
            digests=digests,
            items=inputs.items[0],
            content_key=hashlib.sha256(b"".join(inputs.items[0])).digest(),
            native=native,
            delta=int(native.max()) + 1 - count,
            lowest=int(native[0].min()),
        )

    def _embedded(self, embeds) -> tuple[list[int], dict]:
        """A prompt given as embeddings [tokens, hidden], without token ids: a prompt of pictures,
        one picture for every max_event_tokens rows named by their bytes, so that it is stored
        in events of that many rows (a picture is kept whole in one event) and recalled like any
        other; the sleep replays text events only and leaves these alone.  A model that reads no
        pictures has no placeholder to store them as."""
        placeholder = self.backbone.picture_placeholder()
        if placeholder is None:
            raise ValueError(
                "it is given as embeddings, and this model has no picture "
                "placeholder to store them as"
            )
        rows = torch.as_tensor(embeds).detach()
        rows = rows.reshape(-1, rows.shape[-1]).cpu().contiguous()
        size = int(self.options["max_event_tokens"])
        units = [
            (len(rows[low : low + size]), self.mod._digest([rows.shape[-1]], rows[low : low + size]))
            for low in range(0, len(rows), size)
        ]
        count = len(rows)
        return [placeholder] * count, dict(
            kinds=[IMAGE] * count, units={IMAGE: units, VIDEO: []}
        )

    def _prompt_positions(self, count: int, mm: Optional[dict]) -> torch.Tensor:
        positions = None
        if mm:
            positions = mm.get("positions")
            if positions is None:
                positions = mm.get("mrope_positions")
        if positions is None:
            return torch.arange(count).view(1, -1).expand(self.axes, -1).contiguous()
        positions = torch.as_tensor(positions).long().cpu().reshape(self.axes, -1)
        if positions.shape[1] < count:
            raise ValueError("its positions are shorter than its prompt")
        return positions[:, :count].contiguous()

    def _vision_runs(
        self, kinds: list[int], mm: Optional[dict]
    ) -> tuple[list[int], list[str]]:
        if all(kind == TEXT for kind in kinds):
            return [-1] * len(kinds), []
        units = mm.get("units")
        if units is None and mm.get("owners") is not None:
            features = mm.get("media_features")
            captures = ([self.mod._digest(list(tensor.shape), tensor) for tensor in features]
                        if features is not None else None)
            units = _owned_units(kinds, mm["owners"], captures)
        if units is None:
            if mm.get("pixel_values") is None and mm.get("pixel_values_videos") is None:
                raise ValueError(
                    "its images cannot be identified (no units, no pixels)"
                )
            units = self.mod.vision_units(
                mm.get("image_grid_thw"),
                mm.get("video_grid_thw"),
                mm.get("pixel_values"),
                mm.get("pixel_values_videos"),
                self.host.memory_vision_merge(),
            )
        ((runs, digests),) = self.mod.vision_runs([kinds], units)
        return runs, digests

    # ----- registry (forward thread) -----

    def _drain_releases(self) -> None:
        with self._lock:
            finished, self._released = self._released, []
        for st in finished:
            self._finish(st)

    def _finish(self, st: _Request) -> None:
        if st.cache is not None:
            self._by_cache.pop(id(st.cache), None)
            # Whatever was composed in while decoding is in the states the request leaves.
            st.trail.marks.append((END_OF_REQUEST, self._in_states(st)))
        if self._open_writers.get(st.content_key) is st:
            del self._open_writers[st.content_key]
        if st.slot >= 0:
            self._clear_slot(st.slot)
            self._free_slots.append(st.slot)
            st.slot = -1

    def _active(self, rid) -> Optional[_Request]:
        with self._lock:
            st = self._requests.get(str(rid))
        if st is None or st.released or st.memoryless:
            return None
        return st

    def _open(self, st: _Request) -> None:
        """HF's open_call for one row: maintenance (in the background) and the episode match of
        _open_row, or for a listening request HF's listening row."""
        if not self._free_slots:
            # a request released since this forward began has its slot back first
            self._drain_releases()
        if not self._free_slots:
            raise RuntimeError("V17 memory request exceeded the engine's allocated slots")
        if st.listen is None:
            self._background.flush()
            if self._background.last_error is not None:
                raise RuntimeError("V17 persistent write failed") from self._background.last_error
        inputs = self.mod.CallInputs(
            torch.empty(1, st.prompt_len, 0), torch.ones(1, st.prompt_len, dtype=torch.bool),
            torch.tensor([st.stored], dtype=torch.long), [st.native], [st.kinds], [st.runs], [st.digests])
        token = self.mod._v16_source_context.set(dict(st.source, _owner=self.host))
        self._opening_writes = st.writes
        try:
            with contextlib.ExitStack() as stack:
                if st.listen is not None:
                    stack.enter_context(self.rt.listening(st.listen))
                if st.query:
                    legacy_scope = {key: value for key, value in st.query.items()
                                    if key not in ("procedure", "forecast")}
                    stack.enter_context(self.mod.EpisodicMemoryMixin.memory_query(self.host, **legacy_scope))
                cache = self.rt.open_call(inputs, generating=False)
        finally:
            self._opening_writes = True
            self.mod._v16_source_context.reset(token)
        row = cache.rows[0]
        row.query_revision = st.view_revision
        row.query_highest_seq = st.view_highest
        if st.query:
            row.query_scope = self.rt._scope(row)
        if st.listen is None:
            self.rt.apply_v17_query(row, st.query.get("procedure"), st.query.get("forecast"))
        if st.user and row.writes and row.episode is not None:
            with self.rt.store._transaction() as db:
                old = db.execute("SELECT episode FROM v17_served_requests WHERE rid=?", (st.rid,)).fetchone()
                if old is not None and old[0] != row.episode:
                    raise ValueError("server request identifier was reused for another occurrence")
                db.execute("INSERT OR IGNORE INTO v17_served_requests VALUES(?,?,?)",
                           (st.rid, row.episode, st.source.get("scene")))
        cache.generating, cache.now_ns = True, st.now_ns
        st.cache, st.reader = cache, self.mod.RowMemory(row.episode, 0, False)
        st.slot = self._free_slots.pop()
        st.slot_dirty = True
        st.trail = _Trail(items=st.items, view_key=st.view_key)
        self._keep_trail(st.trail)
        self._by_cache[id(cache)] = st

    def _in_states(self, st: _Request) -> frozenset:
        return frozenset(st.adopted) | frozenset(st.row.reinstated_names)

    def set_kv_capacity(self, tokens: int) -> None:
        """The engine's KV cache holds this many tokens: keep the trails of twice as many."""
        self._trail_budget = max(2 * int(tokens), 1)
        self._evict_trails()

    def _keep_trail(self, trail: _Trail) -> None:
        self._trails.append(trail)
        self._trail_tokens += len(trail.items)
        self._evict_trails()

    def _evict_trails(self) -> None:
        while len(self._trails) > 1 and self._trail_tokens > self._trail_budget:
            self._trail_tokens -= len(self._trails.popleft().items)

    def _adopt_prefix(self, st: _Request, prefix: int) -> None:
        """A request that starts from a radix-cached prefix starts from recurrent states an
        earlier request left there, with the engrams that request had composed in.  They are
        taken as reinstated, so recalling the same events does not compose them twice.  The
        earlier request is the latest one that read the same tokens; the engine does not say."""
        index = self.rt.store.index.by_name
        for trail in reversed(self._trails):
            shared = min(prefix, len(trail.items))
            # the last shared item first: most trails differ there, and the slices are long
            if trail is st.trail or not shared or st.items[shared - 1] != trail.items[shared - 1]:
                continue
            if st.items[:shared] != trail.items[:shared]:
                continue
            names = next(
                (names for position, names in trail.marks if position >= prefix), None
            )
            if names is None:
                continue
            st.adopted = sorted(names)
            st.row.reinstated.update(index[name] for name in names if name in index)
            return

    def _maintain(self, now_ns: int) -> None:
        self._writer.maintain(now_ns, self.mod.MAINTENANCE_PAYLOADS)
        self._writer_epoch += 1

    def _live_state(self, cache, layer: int) -> _LiveState:
        st = self._by_cache[id(cache)]
        return _LiveState(self.engine, layer, st.pool_index, self.device)

    # ----- store writes -----

    def _enqueue(self, cache, records) -> None:
        """MemoryRuntime._store on the background thread: an event of the request's own episode
        is never one of its recall candidates, so a later write changes no read."""
        if not records:
            return
        now_ns = cache.now_ns
        nbytes = sum(_record_bytes(record) for _, record in records)
        with self._lock:
            over = self._queued_bytes + nbytes > self.settings.write_queue_gb * 2**30
        if over:
            self._background.flush()
        if self._background.last_error is not None:
            raise RuntimeError("V17 persistent write failed") from self._background.last_error
        st = self._by_cache.get(id(cache))
        for row, record in records:
            source = dict(st.source) if st is not None else {}
            roles = getattr(row, "v16_roles", ())
            if source.get("observation") is not None:
                anchor = next((offset for offset, role in reversed(roles)
                               if role in ("user", "tool", "observation")), 0)
                source["_observation_start"] = anchor
            for offset, role in reversed(roles):
                if offset <= record.start:
                    source["role"] = role
                    break
            record.source = source
        queued = _Queued(
            spans=[
                (record.episode, record.start, list(record.tokens))
                for _, record in records
            ],
            done=threading.Event(),
            nbytes=nbytes,
        )
        with self._lock:
            self._queued.append(queued)
            self._queued_bytes += nbytes

        def job() -> None:
            try:
                for low in range(0, len(records), WRITE_BATCH):
                    batch = records[low : low + WRITE_BATCH]
                    names = self._writer.write_events(
                        [record for _, record in batch], now_ns
                    )
                    self._writer_epoch += 1
                    for (row, record), name in zip(batch, names):
                        row.written.append(name)
                        row.stored_end = max(
                            row.stored_end, record.start + len(record.tokens)
                        )
            finally:
                with self._lock:
                    self._queued.remove(queued)
                    self._queued_bytes -= queued.nbytes
                queued.done.set()

        self._background.submit(job)

    def _refresh_store(self, force: bool = False) -> None:
        """Read the store when this process wrote to it since the last read, or
        REFRESH_INTERVAL after it (writes of other processes)."""
        epoch, now = self._writer_epoch, time.monotonic()
        stale = (
            epoch != self._refresh_seen or now - self._refreshed_at >= REFRESH_INTERVAL
        )
        if force or stale:
            self._refresh_seen, self._refreshed_at = epoch, now
            try:
                self.rt.store.refresh()
            except sqlite3.OperationalError as error:
                # The index stays as it was read last; the next forward reads again.
                self._refresh_seen = -1
                self._warn_once(
                    "refresh", f"V17 memory: the store could not be read ({error})"
                )
        self._recalls = self.rt.store.index.size > 0

    # ----- geometry -----

    def _native(self, st: _Request, low: int, high: int) -> torch.Tensor:
        """[axes, high - low] native positions of episode indices [low, high) (CPU)."""
        count = st.prompt_len
        parts = []
        if low < count:
            parts.append(st.native[:, low : min(high, count)])
        if high > count:
            generated = torch.arange(max(low, count), high) + st.delta
            parts.append(generated.view(1, -1).expand(self.axes, -1))
        return parts[0] if len(parts) == 1 else torch.cat(parts, dim=1)

    def _unrotate(self, states: torch.Tensor, native: torch.Tensor) -> torch.Tensor:
        """[heads, n, d] at native positions [axes, n] -> before rotary (float32): turning by
        the negated positions undoes the rotation."""
        if self._half == 0:
            return states.float()
        return self.host.memory_rotate(states.float(), -native.to(self.device))

    def _pool_kv(self, st: _Request, layer: int, low: int, high: int):
        """Keys before rotary and values [kv_heads, n, d] (float32) of episode indices
        [low, high), read back from SGLang's KV pool."""
        keys, values = self.engine.key_value(layer, st.pool_index, low, high)
        shape = (high - low, self.kv_heads, self.head_dim)
        keys = self._unrotate(
            keys.reshape(shape).transpose(0, 1), self._native(st, low, high)
        )
        return keys, values.reshape(shape).transpose(0, 1).float()

    def _shift_trig(self, shift: int) -> tuple[torch.Tensor, torch.Tensor]:
        """cos and sin [half] that turn a vector by ``shift`` positions on every axis, read off
        HF's own rotation of unit vectors."""
        held = self._trig.get(shift)
        if held is None:
            probe = torch.zeros(1, 1, self.head_dim, device=self.device)
            probe[..., : self._half] = 1.0
            positions = torch.full(
                (self.axes, 1), shift, dtype=torch.long, device=self.device
            )
            turned = self.host.memory_rotate(probe, positions)[0, 0]
            held = (
                turned[: self._half].clone(),
                turned[self._half : 2 * self._half].clone(),
            )
            self._trig[shift] = held
            while len(self._trig) > 1024:
                self._trig.popitem(last=False)
        return held

    def _turn_part(self, part) -> torch.Tensor:
        """A far context's keys at the positions they were placed at; in the model dtype when
        the prefill kernel reads them (it does its products in it, and the static buffers hold
        them in it), float32 otherwise."""
        rotate = self.host.memory_rotate
        turned = torch.stack(
            [
                rotate(part.keys[head : head + 1], part.positions[head])[0]
                for head in range(self.kv_heads)
            ]
        )
        return turned.to(self.dtype) if self._step.part_kernel else turned

    def _pool_indices(self, forward_batch, rows: int) -> list[int]:
        indices = forward_batch.req_pool_indices_cpu
        if indices is None:
            indices = forward_batch.req_pool_indices
        return [int(index) for index in indices.reshape(-1)[:rows].tolist()]

    # ----- hooks around a forward -----

    def begin_forward(self, forward_batch) -> None:
        if not self.enabled:
            return
        self._profile.forward_begin()
        self._release_cached()
        self._drain_releases()
        if time.monotonic() - self._reported_at >= REPORT_INTERVAL:
            self._report_memory()
        self._plan = None
        mode = forward_batch.forward_mode
        with torch.no_grad():
            if mode.is_decode() or mode.is_target_verify():
                with self._profile.section("step"):
                    self._prepare_step(forward_batch)
            elif mode.is_extend():
                self._extend_mark = self._profile.mark()
                self._peak_begin()
                with self._profile.section("plan"):
                    self._plan = self._plan_extend(forward_batch)

    def states_ready(self, forward_batch) -> None:
        plan = self._plan
        if not self.enabled or plan is None:
            return
        with torch.no_grad(), self._profile.section("states"):
            if plan.pass_index == 1:
                self._reinstate_rows(plan)
                if plan.recalls and any(row.prompt for row in plan.rows):
                    plan.snapshot = self.engine.snapshot_states(
                        forward_batch.req_pool_indices
                    )
                    self._hold_rows(plan)
            else:
                if plan.snapshot is not None:
                    self.engine.restore_states(plan.snapshot)
                    self._release_rows(plan)
                self._reinstate_rows(plan)

    def wants_second_pass(self, forward_batch) -> bool:
        plan = self._plan
        if not self.enabled or plan is None or plan.pass_index > self._rereads:
            return False
        with torch.no_grad(), self._profile.section("vote"):
            changed = self._vote_rows(plan)
        plan.voted = True
        if not changed:
            return False
        self._profile.count("further passes")
        plan.pass_index += 1
        plan.engrams, plan.unfactored, plan.unfactored_bytes = {}, [], 0
        for row in plan.rows:
            row.kv = {}
            if row.request is not None and row.prompt:
                # As HF's restore: the second reading is observed anew.
                hf = row.request.row
                hf.observed, hf.observed_tokens, hf.since_vote = {}, [], 0
                row.heard = False
        return True

    def end_forward(self, forward_batch) -> None:
        plan = self._plan
        self._profile.forward_done("step" if plan is None else "prefill")
        if not self.enabled or plan is None:
            return
        try:
            with torch.no_grad(), self._profile.section("write"):
                for row in plan.rows:
                    if row.request is not None:
                        self._end_row(row.request, row, plan)
        finally:
            self._plan = None
            self._profile.since("prefill forward", self._extend_mark)
            self._peak_end()

    def _peak_begin(self) -> None:
        if self.device.type == "cuda":
            torch.cuda.reset_peak_memory_stats(self.device)
            self._peak_base = torch.cuda.memory_allocated(self.device)

    def _peak_end(self) -> None:
        """Log a prefill's device memory above what was allocated when it began, each time it
        is the largest so far by PEAK_STEP (what the memory's own work, the engine's activations
        included, needs beside the KV cache)."""
        if self.device.type != "cuda" or self._peak_base is None:
            return
        peak = torch.cuda.max_memory_allocated(self.device) - self._peak_base
        self._peak_base = None
        if peak >= self._peak_logged + PEAK_STEP:
            self._peak_logged = peak
            logger.info(
                "V17 memory: a prefill took %.2f GiB of device memory above what was allocated "
                "when it began (the largest so far)",
                peak / 2**30,
            )

    def span_starts(self, forward_batch) -> Optional[torch.Tensor]:
        plan = self._plan
        if not self.enabled or plan is None:
            return None
        return plan.span_bounds

    def take_span_states(self, layer_id, states, log_decay) -> None:
        plan = self._plan
        if not self.enabled or plan is None or plan.span_bounds is None:
            return
        with torch.no_grad(), self._profile.section("factor"):
            picked = states.index_select(0, plan.event_spans)
            decay = log_decay.index_select(0, plan.event_spans).float()
            held = plan.unfactored
            if held and held[0][1].shape != picked.shape:
                self._factor_spans(plan)
            plan.unfactored.append((layer_id, picked, decay))
            plan.unfactored_bytes += picked.numel() * picked.element_size()
            if plan.unfactored_bytes >= FACTOR_BYTES:
                self._factor_spans(plan)

    def _factor_spans(self, plan: _Plan) -> None:
        """Factor the span states handed over so far, the layers together.  A pass that is read
        again leaves its states unfactored unless they outgrew FACTOR_BYTES."""
        held = plan.unfactored
        if not held:
            return
        if len(held) == 1:
            states = held[0][1].unsqueeze(0)
        else:
            states = torch.stack([picked for _, picked, _ in held])
        # [layers, events, ...]: a few events at a time, all layers held together
        step = max(1, FACTOR_CHUNK // (6 * states[:, :1].numel()))
        factors = [
            self.mod.factor_state(states[:, low : low + step], self.state_rank)
            for low in range(0, states.shape[1], step)
        ]
        left = torch.cat([part[0] for part in factors], dim=1)
        right = torch.cat([part[1] for part in factors], dim=1)
        for index, (layer, _, decay) in enumerate(held):
            plan.engrams[layer] = (left[index], right[index], decay)
        plan.unfactored, plan.unfactored_bytes = [], 0

    def merge(self, layer_id, q, o_local, lse_local, forward_batch, k=None, v=None):
        if not self.enabled or layer_id not in self._layer_slot:
            return o_local
        mode = forward_batch.forward_mode
        total = q.shape[0]
        queries = q.reshape(total, self.heads, self.head_dim)
        local = o_local.reshape(total, self.heads, self.head_dim)
        lse = lse_local.reshape(total, self.heads)
        if mode.is_decode() or mode.is_target_verify():
            slot = self._layer_slot[layer_id]
            out = self._merge_step(
                slot, queries, local, lse, int(forward_batch.batch_size)
            )
        elif mode.is_extend() and self._plan is not None:
            with torch.no_grad(), self._profile.section("merge (prefill)"):
                out = self._merge_extend(layer_id, queries, local, lse, k, v)
        else:
            return o_local
        return o_local if out is local else out.reshape(o_local.shape)

    # ----- EXTEND: plan -----

    def _plan_extend(self, forward_batch) -> _Plan:
        rids = list(forward_batch.rids or [])
        prefix = forward_batch.extend_prefix_lens_cpu
        lengths = forward_batch.extend_seq_lens_cpu
        pools = self._pool_indices(forward_batch, len(rids))
        with self._profile.section("plan: refresh"):
            self._refresh_store(force=True)
        rows, offset = [], 0
        for index, rid in enumerate(rids):
            start, count = int(prefix[index]), int(lengths[index])
            st = self._active(rid)
            if st is not None and st.cache is None:
                self._open(st)
                st = None if st.memoryless else st
            row = _Row(request=st, offset=offset, start=start, end=start + count)
            offset += count
            if st is not None:
                st.pool_index = pools[index]
                self._plan_row(st, row)
            rows.append(row)
        self._recalls = self.rt.store.index.size > 0
        plan = _Plan(rows=rows, total=offset, recalls=self._recalls)
        for row in rows:
            if row.request is not None and plan.recalls:
                self._vote_before(row.request, row)
        self._plan_spans(plan)
        return plan

    def _plan_row(self, st: _Request, row: _Row) -> None:
        """What the row reads and which of its tokens this forward writes, as events of at most
        max_event_tokens text tokens with every image and frame whole."""
        row.prompt = row.start < st.prompt_len
        if st.done == 0 and row.start > 0:
            self._adopt_prefix(st, row.start)
        self._take_step_records(st, row.start)
        st.step_serial = -1
        st.slot_dirty = True
        hf = st.row
        if not hf.writes:
            return
        low = max(row.start, hf.write_from, st.written_upto)
        high = min(row.end, st.prompt_len)
        if low >= high:
            return
        row.write_low, row.write_high = low, high
        runs = st.runs[low:high]
        cuts = self.mod.event_cuts(
            [None] * len(runs),
            runs,
            0,
            collections.deque(),
            self.options["max_event_tokens"],
            st.stored[low:high],
            self.rt.turn_starts,
        )
        bounds = [0, *cuts, high - low]
        row.cuts = [after - before for before, after in zip(bounds, bounds[1:])]

    def _vote_before(self, st: _Request, row: _Row) -> None:
        """Before the pass, as HF before a chunk: the row reconsiders what it recalls from what
        its earlier passes asked."""
        self._flush_pending(st)
        self.rt._vote(st.cache, due=row.prompt, rows=[st.reader])
        self._trace_vote(st, f"before@{row.start}")

    def _plan_spans(self, plan: _Plan) -> None:
        """Cut the forward's tokens into spans: every event is one, and so is every stretch that
        is not written.  The recurrent layers return each span's state read from zero."""
        writes = [row for row in plan.rows if row.write_high > row.write_low]
        if not self.recurrent_layer_ids or not writes:
            return
        bounds, events = [0], []
        for row in plan.rows:
            base = row.offset - row.start
            if row.write_high <= row.write_low:
                if row.end > row.start:
                    bounds.append(base + row.end)
                continue
            if row.write_low > row.start:
                bounds.append(base + row.write_low)
            row.first_event = len(events)
            position = row.write_low
            for length in row.cuts:
                position += length
                events.append(len(bounds) - 1)
                bounds.append(base + position)
            if row.end > row.write_high:
                bounds.append(base + row.end)
        plan.span_bounds = torch.tensor(bounds, dtype=torch.int32, device=self.device)
        plan.event_spans = torch.tensor(events, dtype=torch.long, device=self.device)

    def _hold_rows(self, plan: _Plan) -> None:
        """What each request's states hold of the memory at the forward's snapshot."""
        for row in plan.rows:
            if row.request is not None:
                hf = row.request.row
                row.held = (set(hf.reinstated), list(hf.reinstated_names))

    def _release_rows(self, plan: _Plan) -> None:
        """The states are back at the snapshot: so is the account of what they hold, and every
        event recalled since is composed in again."""
        for row in plan.rows:
            if row.request is not None and row.held is not None:
                hf = row.request.row
                hf.reinstated, hf.reinstated_names = set(row.held[0]), list(row.held[1])

    def _reinstate_rows(self, plan: _Plan) -> None:
        for row in plan.rows:
            if row.request is not None:
                self.rt._reinstate(row.request.cache)
                self._trace_states(row.request, plan.pass_index)

    # ----- EXTEND: merge -----

    def _merge_extend(self, layer: int, q, o_local, lse_local, k, v):
        plan = self._plan
        if plan.total > q.shape[0]:
            self._warn_once(
                "tokens",
                "V17 memory: a forward has fewer tokens than its requests; it "
                "runs without memory",
            )
            return o_local
        out = None
        for row in plan.rows:
            st = row.request
            if st is None or row.end <= row.start:
                continue
            piece = slice(row.offset, row.offset + row.end - row.start)
            if plan.recalls and (row.prompt or plan.pass_index == 1):
                with self._profile.section("merge: listen"):
                    self._listen(st, row, layer, q[piece], lse_local[piece])
            if k is not None and v is not None:
                self._keep_kv(row, layer, k, v)
            parts = self._row_parts(st, layer, row.start)
            if parts is not None:
                if out is None:
                    out = o_local.clone()
                self._merge_blocks(
                    parts, q[piece], o_local[piece], lse_local[piece], out[piece]
                )
        return o_local if out is None else out

    def _vote_queries(self, q: torch.Tensor, native: torch.Tensor) -> torch.Tensor:
        """Queries [n, heads, d] as the backend got them -> [heads, n, d] as HF's vote reads
        them (a copy, in the model's dtype)."""
        queries = q.transpose(0, 1)
        if self._unrotate_votes:
            return self._unrotate(queries, native).to(self.dtype)
        return queries.to(self.dtype, copy=True)

    def _listen(self, st: _Request, row: _Row, layer: int, q, lse) -> None:
        """Keep what the pass asked at one memory layer for the next vote: the queries and the
        local log-sum-exp of the row's last VOTE_WINDOW tokens."""
        window = min(q.shape[0], VOTE_WINDOW)
        native = self._native(st, row.end - window, row.end)
        queries = self._vote_queries(q[-window:], native)
        grouped = (
            lse[-window:]
            .float()
            .t()
            .reshape(self.kv_heads, self.groups, window)
            .clone()
        )
        hf = st.row
        self.rt._observe(hf, layer, queries, grouped, native, self.scale)
        held = hf.observed[layer]
        if held[0].shape[1] > VOTE_WINDOW:
            # copies: a view would keep the whole concatenation the core made
            hf.observed[layer] = (
                held[0][:, -VOTE_WINDOW:].clone(),
                held[1][:, :, -VOTE_WINDOW:].clone(),
                held[2][:, -VOTE_WINDOW:].clone(),
                held[3],
            )

    def _hear(self, st: _Request, row: _Row) -> None:
        """Count the pass's tokens towards the next vote (HF's _heard)."""
        window = min(row.end - row.start, VOTE_WINDOW)
        tokens = [
            st.heard[index] if index < st.prompt_len else -1
            for index in range(row.end - window, row.end)
        ]
        hf = st.row
        self.rt._heard(st.cache, [tokens])
        hf.observed_tokens = hf.observed_tokens[-VOTE_WINDOW:]
        row.heard = True

    def _vote_rows(self, plan: _Plan) -> bool:
        """After pass 1: every row that read prompt tokens decides what to recall for them.
        Returns whether any decision changed, that is, whether the forward is read again."""
        changed = False
        if not plan.recalls:
            return False
        for row in plan.rows:
            st = row.request
            if st is None or row.end <= row.start:
                continue
            self._hear(st, row)
            if row.prompt:
                changed |= self.rt._vote(st.cache, due=True, rows=[st.reader])
                self._trace_vote(st, f"prompt@{row.start}-{row.end}")
        return changed

    def _keep_kv(self, row: _Row, layer: int, k, v) -> None:
        """The pass's own keys and values of the tokens it writes (copies: the forward's
        buffers are reused by later layers)."""
        if row.write_high <= row.write_low:
            return
        low = row.offset + row.write_low - row.start
        high = low + row.write_high - row.write_low
        shape = (high - low, self.kv_heads, self.head_dim)
        row.kv[layer] = (
            k[low:high].reshape(shape).clone(),
            v[low:high].reshape(shape).clone(),
        )

    def _parts(self, st: _Request, layer: int, upto: int) -> _Parts:
        """What the request attends beyond its local context at one layer: the far context HF
        builds from its recall, and where that leaves the local context.  Rebuilt when the
        recall changes."""
        hf = st.row
        far = self.rt._far_context(
            st.cache, 0, layer, self._probe, 0, self._first_index
        )
        hf.selection[layer] = far
        held = st.parts.get(layer)
        if held is not None and held.far is far:
            return held
        if far is not None:
            placements = [copy.copy(placement) for placement in far.placements]
        else:
            placements = [self.mod.Placement() for _ in range(self.kv_heads)]
        shifts = tuple(
            self.mod.place_span(placement, st.lowest, st.lowest, hf.episode, 0, upto)
            for placement in placements
        )
        held = _Parts(far=far, shifts=shifts)
        st.parts[layer] = held
        return held

    def _merge_row(self, st: _Request, layer: int, q, o_local, lse_local, upto: int):
        """One request's tokens at one memory layer: q [n, heads, d] as the backend got them,
        the local output and log-sum-exp -> the merged output [n, heads, d] (float32), or None
        when the request attends nothing but its local context."""
        parts = self._row_parts(st, layer, upto)
        if parts is None:
            return None
        out = torch.empty(
            q.shape[0], self.heads, self.head_dim, dtype=torch.float32, device=q.device
        )
        self._merge_blocks(parts, q, o_local, lse_local, out)
        return out

    def _row_parts(self, st: _Request, layer: int, upto: int) -> Optional[_Parts]:
        """What a request attends beyond its local context at one layer; None for nothing."""
        with self._profile.section("merge: far context"):
            parts = self._parts(st, layer, upto)
        if parts.far is None:
            return None
        return parts

    def _merge_blocks(self, parts: _Parts, q, o_local, lse_local, out) -> None:
        """The merged output written into `out` [n, heads, d] a QUERY_BLOCK at a time: no
        float32 copy of the whole row is made."""
        for low in range(0, q.shape[0], QUERY_BLOCK):
            high = low + QUERY_BLOCK
            out[low:high] = self._merge_block(
                parts, q[low:high], o_local[low:high], lse_local[low:high]
            )

    def _merge_block(self, parts: _Parts, q, o_local, lse_local):
        count = q.shape[0]
        shape = (self.kv_heads, self.groups * count, self.head_dim)
        queries = self._shifted(q.transpose(0, 1).reshape(shape), parts.shifts)
        out = o_local.float().transpose(0, 1).reshape(shape)
        lse = lse_local.float().t().reshape(shape[:2])
        far = parts.far
        if far.turned is None:
            far.turned = self._turn_part(far)
        out, lse = self._step.merge_part(queries, out, lse, far)
        return out.reshape(self.heads, count, self.head_dim).transpose(0, 1)

    def _shifted(self, grouped: torch.Tensor, shifts: tuple) -> torch.Tensor:
        """Queries [kv_heads, n, d] at their native positions -> behind the remembered context
        of each KV head (HF turns them at native + shift; rotations add up)."""
        if self._half == 0 or not any(shifts):
            return grouped.float()
        count = grouped.shape[1]
        rotate = self.host.memory_rotate
        turned = []
        for head, shift in enumerate(shifts):
            positions = torch.full(
                (self.axes, count), shift, dtype=torch.long, device=self.device
            )
            turned.append(rotate(grouped[head : head + 1].float(), positions)[0])
        return torch.stack(turned)

    # ----- EXTEND: after the final pass -----

    def _end_row(self, st: _Request, row: _Row, plan: _Plan) -> None:
        if plan.recalls and row.end > row.start and not row.heard:
            self._hear(st, row)
        self._write_row(st, row, plan)
        st.done = max(st.done, row.end)
        st.trail.marks.append((row.end, self._in_states(st)))
        if row.end >= st.prompt_len and not st.prompt_done:
            self._end_prompt(st)

    def _end_prompt(self, st: _Request) -> None:
        st.prompt_done = True
        st.trail.decision = self._decision(st.row)
        if self._open_writers.get(st.content_key) is st:
            del self._open_writers[st.content_key]
        if st.listen is not None:
            self._put_ballot(st.rid, self.rt.ballot(st.row))
        elif st.user and not st.twin:
            self._wake_records(st)

    def _wake_records(self, st: _Request) -> None:
        """HF's wake records of the prompt's decision, applied on the writer thread.  The cue on
        what the request wrote is added there, behind the writes that name its events: HF's
        rule (every event the row wrote, when anything was recalled) on the names they got."""
        edits = self.rt.wake_records(st.row, st.now_ns, written=[])
        if not edits:
            return
        row, writer = st.row, self._writer

        def job() -> None:
            seqs = [writer.recall(name)["seq"] for name in row.written]
            writer.edit(edits + ([("cue", dict(seqs=seqs))] if seqs else []))
            self._writer_epoch += 1

        self._background.submit(job)

    def _put_ballot(self, rid: str, ballot) -> None:
        with self._ballot_ready:
            self.dream_ballots[rid] = ballot
            while len(self.dream_ballots) > BALLOTS_KEPT:
                self.dream_ballots.popitem(last=False)
            self._ballot_ready.notify_all()

    def take_ballot(self, rid: str, timeout: float):
        """The ballot a listening request left when its prompt was read (HF Ballot); None when it
        read no memory or none came within `timeout` seconds."""
        with self._ballot_ready:
            self._ballot_ready.wait_for(lambda: rid in self.dream_ballots, timeout)
            return self.dream_ballots.pop(rid, None)

    def _decision(self, hf) -> _Decision:
        names = self.rt.store.index.names
        return _Decision(
            recall=[names[event] for event in hf.recall],
            votes={names[event]: vote for event, vote in hf.votes.items()},
            linked={names[event]: vote for event, vote in hf.linked.items()},
            replaced={
                names[old]: None if new is None else names[new]
                for old, new in hf.replaced.items()
            },
            ballot={names[event]: vote for event, vote in hf.ballot.items()},
            bar=hf.bar,
            elected_on=None if hf.elected_on is None else list(hf.elected_on),
            read_decay=hf.read_decay,
            read_tokens=hf.read_tokens,
        )

    def _write_row(self, st: _Request, row: _Row, plan: _Plan) -> None:
        """Hand the prompt tokens of this forward to HF's record building.  Generated tokens are
        never written."""
        hf = st.row
        if not hf.writes:
            return
        self._write_cached(st, min(row.start, st.prompt_len))
        if row.write_low < row.write_high:
            low, high = row.write_low, row.write_high
            self._fill_pending(
                st, low, high, lambda layer: self._forward_kv(st, row, layer)
            )
            self._close_events(st, row.cuts, self._row_engrams(plan, row))
            st.written_upto = high

    def _write_cached(self, st: _Request, upto: int) -> None:
        """Prompt tokens below `upto` the engine's prefix cache spared this request and no
        episode holds: their keys and values are in the pool; no recurrent layer read them, so
        no engram."""
        low = max(st.row.write_from, st.written_upto)
        if low >= upto:
            return
        self._fill_pending(
            st, low, upto, lambda layer: self._pool_kv(st, layer, low, upto)
        )
        runs = st.runs[low:upto]
        cuts = self.mod.event_cuts(
            [None] * len(runs),
            runs,
            0,
            collections.deque(),
            self.options["max_event_tokens"],
            st.stored[low:upto],
            self.rt.turn_starts,
        )
        bounds = [0, *cuts, len(runs)]
        lengths = [after - before for before, after in zip(bounds, bounds[1:])]
        self._close_events(st, lengths, None)
        st.written_upto = upto

    def _forward_kv(self, st: _Request, row: _Row, layer: int):
        """Keys before rotary and values [kv_heads, n, d] of the tokens the row writes: the ones
        the final pass gave the backend, else the pool's."""
        held = row.kv.get(layer)
        if held is None:
            return self._pool_kv(st, layer, row.write_low, row.write_high)
        native = self._native(st, row.write_low, row.write_high)
        return self._unrotate(held[0].transpose(0, 1), native), held[1].transpose(
            0, 1
        ).float()

    def _fill_pending(
        self, st: _Request, low: int, high: int, source: Callable
    ) -> None:
        """The row's pending buffers as HF's _after_chunk leaves them for tokens [low, high)."""
        hf = st.row
        for layer in self.layers:
            keys, values = source(layer)
            hf.pending_k[layer] = keys.to(self.dtype).cpu()
            hf.pending_v[layer] = values.to(self.dtype).cpu()
        hf.pending_tokens = list(st.stored[low:high])
        hf.pending_runs = list(st.runs[low:high])
        hf.pending_native = [st.native[:, low:high].clone()]
        hf.pending_start = low
        for index in range(low, high):
            run = st.runs[index]
            if run >= 0:
                hf.run_digests[run] = (st.digests[run], st.kinds[index])

    def _close_events(
        self, st: _Request, lengths: list[int], engrams: Optional[list]
    ) -> None:
        records = []
        for index, length in enumerate(lengths):
            self._closing_engram = None if engrams is None else engrams[index]
            records.append((st.row, self.rt._close(st.row, length)))
        self._closing_engram = None
        self.rt._store(st.cache, records)

    def _row_engrams(self, plan: _Plan, row: _Row) -> Optional[list]:
        """The state engram of each of the row's events, from what the recurrent layers handed
        over in the final pass; None when the forward carried none."""
        if plan.span_bounds is None:
            return None
        with self._profile.section("factor"):
            self._factor_spans(plan)
        layers = self.recurrent_layer_ids
        if any(layer not in plan.engrams for layer in layers):
            self._warn_once(
                "engrams",
                "V17 memory: a recurrent layer returned no span states; events "
                "are written without state engrams",
            )
            return None
        picked = slice(row.first_event, row.first_event + len(row.cuts))
        left, right, decay = (
            torch.stack(
                [plan.engrams[layer][part][picked] for layer in layers], dim=1
            ).cpu()
            for part in range(3)
        )
        return [
            self.mod.StateEngram(left[index], right[index], decay[index])
            for index in range(len(row.cuts))
        ]

    # ----- DECODE / TARGET_VERIFY: the eager step before the replay -----

    def _prepare_step(self, forward_batch) -> None:
        rids = list(forward_batch.rids or [])
        rows = len(rids)
        if rows == 0:
            return
        slots, on = [0] * self.max_rows, [False] * self.max_rows
        tokens = forward_batch.input_ids.numel() // rows
        if rows > self.max_rows or tokens > self.tokens_per_slot:
            self._warn_once(
                "step",
                f"V17 memory: a {rows}-row x {tokens}-token step exceeds the "
                f"static buffers ({self.max_rows} rows x {self.tokens_per_slot} tokens); it "
                "runs without memory",
            )
        else:
            with self._profile.section("step: refresh"):
                self._refresh_store()
                firsts = self._step_firsts(forward_batch, rows)
                pools = self._pool_indices(forward_batch, rows)
            for index, rid in enumerate(rids):
                st = self._active(rid)
                if st is None:
                    continue
                st.pool_index = pools[index]
                if st.cache is None:
                    with self._profile.section("step: open"):
                        self._open_served(st, firsts[index])
                if st.cache is None or st.slot < 0:
                    continue
                with self._profile.section("step: records"):
                    self._take_step_records(st, firsts[index])
                with self._profile.section("step: recall"):
                    self._advance_recall(st, firsts[index])
                slots[index], on[index] = st.slot, True
                st.step_row, st.step_tokens = index, tokens
                st.step_serial = self._step_serial + 1
        self._step_serial += 1
        self._step_ids = forward_batch.input_ids
        self._bind_rows(slots, on)

    def _bind_rows(self, slots: list, on: list) -> None:
        """Bind a step's rows to slots; the device copies change only when the binding does."""
        if slots != self._row_slots or on != self._row_on:
            b = self._buffers
            b.row_slot.copy_(torch.tensor(slots, dtype=torch.long))
            b.row_on.copy_(torch.tensor(on, dtype=torch.float32))
            self._row_slots, self._row_on = slots, on

    def idle_step(self) -> None:
        """A step the engine replays without telling the manager (no row of it reads the
        memory): every row of the captured merge then reads nothing."""
        if not self.enabled:
            return
        self._drain_releases()
        self._bind_rows([0] * self.max_rows, [False] * self.max_rows)

    def _open_served(self, st: _Request, first: int) -> None:
        """A request first seen in a decoding step: the engine answered its prompt from an
        earlier request's checkpoint without a forward (vLLM's boundary-checkpoint cache).  Its
        states, keys and first token are that request's, so it starts from what that request
        had recalled and composed in when the prompt ended."""
        self._open(st)
        if st.memoryless:
            return
        source = next(
            (
                trail
                for trail in reversed(self._trails)
                if trail is not st.trail
                and trail.decision is not None
                and trail.view_key == st.view_key
                and trail.items == st.items
            ),
            None,
        )
        if source is None:
            self._adopt_prefix(st, st.prompt_len)
        else:
            self._take_decision(st, source)
        if st.row.writes:
            self._write_cached(st, st.prompt_len)
        st.done = first
        st.trail.marks.append((st.prompt_len, self._in_states(st)))
        self._end_prompt(st)
        self._trace_vote(st, f"served@{first}")

    def _take_decision(self, st: _Request, source: _Trail) -> None:
        """The decision and the composed events of `source` at the end of the same prompt;
        events forgotten since are left out."""
        index, decision, hf = self.rt.store.index.by_name, source.decision, st.row
        names = next(
            (names for position, names in source.marks if position >= st.prompt_len),
            frozenset(),
        )
        st.adopted = sorted(names)
        hf.reinstated.update(index[name] for name in names if name in index)
        hf.recall = [index[name] for name in decision.recall if name in index]
        hf.votes = {
            index[name]: vote for name, vote in decision.votes.items() if name in index
        }
        hf.linked = {
            index[name]: vote for name, vote in decision.linked.items() if name in index
        }
        hf.replaced = {
            index[old]: None if new is None else index.get(new)
            for old, new in decision.replaced.items()
            if old in index
        }
        hf.ballot = {
            index[name]: vote for name, vote in decision.ballot.items() if name in index
        }
        hf.bar = decision.bar
        if decision.elected_on is not None:
            hf.elected_on = list(decision.elected_on)
        hf.read_decay, hf.read_tokens = decision.read_decay, decision.read_tokens

    def _step_firsts(self, forward_batch, rows: int) -> list[int]:
        """The position of each row's first token of the step: seq_len in TARGET_VERIFY,
        seq_len - 1 in DECODE."""
        seq_lens = forward_batch.seq_lens_cpu
        if seq_lens is None:
            seq_lens = forward_batch.seq_lens
        back = 0 if forward_batch.forward_mode.is_target_verify() else 1
        return [int(length) - back for length in seq_lens.reshape(-1)[:rows].tolist()]

    def _take_step_records(self, st: _Request, first: int) -> None:
        """Account for the tokens accepted since the request's last step: their queries and
        log-sum-exp, which that step recorded, move to the slot's observation window (device
        copies, no host sync)."""
        accepted = first - st.done
        if accepted <= 0:
            return
        if st.vote_every == 0:
            st.vote_every = self.mod.RESELECT_TOKENS
        st.done = first
        st.unvoted += accepted
        # only the tokens right before the next vote are kept: they are what it asks with
        near = st.vote_every - st.unvoted <= self.mod.RESELECT_TOKENS
        recorded = (
            self._decode_votes
            and near
            and st.step_serial == self._step_serial
            and self._recalls
            and st.slot >= 0
        )
        used = (
            min(accepted, st.step_tokens, self._window - st.pending) if recorded else 0
        )
        if used <= 0:
            return
        b, slot, at = self._buffers, st.slot, st.pending
        if at == 0:
            st.pending_from = first - accepted
        b.obs_q[:, slot, at : at + used].copy_(b.rec_q[:, st.step_row, :used])
        b.obs_lse[:, slot, at : at + used].copy_(b.rec_lse[:, st.step_row, :used])
        ids = self._step_ids.reshape(-1, st.step_tokens)[st.step_row, :used]
        b.obs_ids[slot, at : at + used].copy_(ids)
        st.pending += used

    def _flush_pending(self, st: _Request) -> None:
        """Move the slot's observation window into the row, where HF's vote reads it."""
        count = st.pending
        if count == 0:
            return
        b, slot, hf = self._buffers, st.slot, st.row
        ids = b.obs_ids[slot, :count].tolist()
        native = self._native(st, st.pending_from, st.pending_from + count)
        for index, layer in enumerate(self.layers):
            queries = self._vote_queries(b.obs_q[index, slot, :count], native)
            lse = b.obs_lse[index, slot, :count].t()
            lse = lse.reshape(self.kv_heads, self.groups, count).clone()
            self.rt._observe(hf, layer, queries, lse, native, self.scale)
        self.rt._heard(st.cache, [ids])
        st.pending = 0

    def _advance_recall(self, st: _Request, first: int) -> None:
        """Vote again once the request's vote interval has been accepted (RESELECT_TOKENS, then
        doubling), and bring the slot's static buffers up to date."""
        changed = False
        due = self._decode_votes and st.vote_every and st.unvoted >= st.vote_every
        if self._recalls and due:
            with self._profile.section("step: vote"):
                self._flush_pending(st)
                # As HF: events recalled here are composed into the recurrent states behind
                # what the request has read; in front they would be what it read last.
                changed = self.rt._vote(st.cache, due=True, rows=[st.reader])
                if changed:
                    self.rt._recollect(st.cache, [first])
                self._trace_vote(st, f"decode@{first}")
            st.unvoted = 0
            st.vote_every = min(2 * st.vote_every, DECODE_VOTE_MAX)
        if changed or st.slot_dirty:
            with self._profile.section("step: slot"):
                self._write_slot(st, first)
            st.slot_dirty = False

    def _write_slot(self, st: _Request, upto: int) -> None:
        slot, on = st.slot, False
        for index, layer in enumerate(self.layers):
            parts = self._parts(st, layer, upto)
            on = on or parts.far is not None
            held = st.slot_parts.get(layer)
            if held is parts:
                continue
            if held is None or held.far is not parts.far:
                self._write_far(index, slot, parts.far)
            if held is None or held.shifts != parts.shifts:
                self._write_trig(index, slot, parts.shifts)
            st.slot_parts[layer] = parts
        if on != self._slot_on[slot]:
            self._buffers.slot_on[slot] = float(on)
            self._slot_on[slot] = on

    def _write_far(self, index: int, slot: int, far) -> None:
        b, cap = self._buffers, self._far_len
        b.far_bias[index, slot].fill_(-math.inf)
        b.far_len[index, slot].zero_()
        if far is None:
            return
        if far.turned is None:
            far.turned = self._turn_part(far)
        length = far.keys.shape[1]
        if length > cap:
            self._warn_once(
                "far",
                f"V17 memory: a far context exceeds the static buffer "
                f"({cap} tokens); its tail is not attended while decoding",
            )
            length = cap
        b.far_k[index, slot, :, :length].copy_(far.turned[:, :length])
        b.far_v[index, slot, :, :length].copy_(far.values[:, :length])
        b.far_bias[index, slot, :, :length].masked_fill_(far.valid[:, :length], 0.0)
        b.far_len[index, slot].fill_(length)

    def _write_trig(self, index: int, slot: int, shifts: tuple) -> None:
        if self._half == 0:
            return
        b = self._buffers
        for head, shift in enumerate(shifts):
            cos, sin = self._shift_trig(shift)
            b.q_cos[index, slot, head].copy_(cos)
            b.q_sin[index, slot, head].copy_(sin)

    def _clear_slot(self, slot: int) -> None:
        b = self._buffers
        b.far_bias[:, slot].fill_(-math.inf)
        b.far_len[:, slot].zero_()
        b.slot_on[slot] = 0.0
        self._slot_on[slot] = False

    # ----- DECODE / TARGET_VERIFY: the merge (captured into CUDA graphs) -----

    def _merge_step(self, index: int, q, o_local, lse_local, rows: int):
        """Tensor-only merge over the static buffers: fixed shapes, no host sync, no
        data-dependent Python.  Records q and lse_local for the next eager step."""
        total = q.shape[0]
        if rows > self.max_rows or total % rows or total // rows > self.tokens_per_slot:
            # Runs at capture and in eager steps only; a replay of such a graph says nothing.
            self._warn_once(
                "graph",
                f"V17 memory: a step of {rows} rows x {total / rows:g} tokens does not fit "
                f"the static buffers ({self.max_rows} rows x {self.tokens_per_slot} tokens); "
                "steps of that size run without memory",
            )
            return o_local
        return self._step.merge(index, q, o_local, lse_local, rows)


__all__ = ["V17MemoryManager", "ManagerSettings"]
