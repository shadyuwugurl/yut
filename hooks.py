# Copyright 2023-2026 SGLang Team
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ==============================================================================
"""The functions SGLang's core files call for the V17 episodic memory.

Every function returns at once unless `install` built an enabled
``V17MemoryManager`` for this process's target model, so any other model, a
draft model and ``SGLANG_V17_MEMORY=0`` run exactly as without this package.

This module imports nothing heavy: config loading imports the package before
the engine exists. The engine-side work lives in ``engine.py``, which
`install` imports; `install` also starts the memory's sleeping thread
(``sleep.py``), which reaches this server over its own HTTP API.
"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Set

import msgspec
import torch

from sglang.srt.constants import HEALTH_CHECK_RID_PREFIX
from sglang.srt.environ import envs

if TYPE_CHECKING:
    from sglang.srt.managers.schedule_batch import Req
    from sglang.srt.model_executor.forward_batch_info import ForwardBatch
    from sglang.srt.model_executor.model_runner import ModelRunner
    from sglang.srt.v17.arch import V17Info

logger = logging.getLogger(__name__)

# rid prefix of the start-up warm-up request, which must write no memories.
WARMUP_RID_PREFIX = "V17_WARMUP"
_NO_WRITE_RID_PREFIXES = (WARMUP_RID_PREFIX, HEALTH_CHECK_RID_PREFIX)
# Cached free device memory (GiB) past which the manager hands it back to the driver. Arbitrary.
RELEASE_CACHED_GB = 1.0

# The processor tensors the manager identifies pictures by, per modality name:
# (payload key of the pixels, payload key and item key of the grid).
_VISION_KEYS = {
    "IMAGE": ("pixel_values", "image_grid_thw"),
    "VIDEO": ("pixel_values_videos", "video_grid_thw"),
}
# SGLang's modalities as the HF core's token kinds.
_KINDS = {"IMAGE": 1, "VIDEO": 2, "AUDIO": 3}


class _State(msgspec.Struct):
    """What `install` built, and the target forward now running."""

    manager: Any = None
    # engine.EngineAccess of the target runner.
    access: Any = None
    # The engine module, imported by `install`.
    engine: Any = None
    # id() of the target model's RadixAttention modules that carry the memory:
    # a draft model's attention layers can share their layer ids.
    memory_layers: FrozenSet[int] = frozenset()
    # id() of the target model's recurrent modules -> global layer id.
    recurrent_layers: Dict[int, int] = {}
    # The batch ModelRunner.forward was given; the model sees a copy of it.
    live_batch: Any = None
    # Fields of the live batch a forward consumes in place, as they were
    # before it: (mamba_track_indices, mm_inputs).
    consumed_fields: tuple = (None, None)
    registered_rids: Set[str] = set()
    warned: Set[str] = set()


_state = _State()
# The scheduler registers and releases; the forward path reads the registry.
_lock = threading.Lock()


def _warn_once(key: str, message: str, *args) -> None:
    if key not in _state.warned:
        _state.warned.add(key)
        logger.warning(message, *args)


# ===== Startup =====


def _forget_weight_pages(model_path) -> None:
    """The weights are on the device: their files' page cache is of no further use."""
    from pathlib import Path

    from sglang.srt.v17.memory import forget_file_pages

    forget_file_pages(sorted(Path(str(model_path)).glob("*.safetensors")))


def install(model_runner: ModelRunner) -> Optional[Any]:
    """Build the memory manager of a V17 target model; None for anything else.

    Runs after the weights, the pools and the attention backend exist and
    before any CUDA graph is captured: the manager's static buffers are
    captured by address. Takes the runner because the engine access reads a
    dozen of its collaborators; it only reads them.
    """
    info = model_runner.model_config.v17
    if info is None or model_runner.is_draft_worker:
        return None
    _forget_weight_pages(model_runner.model_config.model_path)
    if _state.manager is not None:
        # Graphs already captured hold the installed manager's buffers.
        return _state.manager
    if not envs.SGLANG_V17_MEMORY.get():
        logger.info(
            "V17 memory is off (SGLANG_V17_MEMORY=0): serving %s as %s.",
            info.architecture,
            info.native_architecture,
        )
        return None

    from sglang.srt.v17 import engine
    from sglang.srt.v17.memory import ManagerSettings, V17MemoryManager

    engine.check_engine(model_runner)
    access = engine.build_engine_access(model_runner)
    settings = ManagerSettings.from_environment()
    if settings.release_cached_gb is None:
        # SGLang sizes its pools once; a peak of the memory's own work need not stay reserved.
        settings = msgspec.structs.replace(settings, release_cached_gb=RELEASE_CACHED_GB)
    manager = V17MemoryManager(
        info=info,
        model_path=model_runner.model_config.model_path,
        engine=access,
        device=access.device,
        max_slots=access.num_running_requests,
        tokens_per_slot=engine.decode_tokens_per_request(model_runner),
        settings=settings,
        quiet_rids=_NO_WRITE_RID_PREFIXES,
    )
    if not manager.enabled:
        return None
    manager.set_kv_capacity(int(model_runner.max_total_num_tokens))
    layers = engine.resolve_layers(
        backbone=access.backbone,
        memory_layer_ids=manager.memory_layer_ids,
        recurrent_layer_ids=manager.recurrent_layer_ids,
    )
    _state.manager = manager
    _state.access = access
    _state.engine = engine
    _state.memory_layers = layers.memory
    _state.recurrent_layers = layers.recurrent
    logger.info(
        "V17 memory installed for %s (%s): memory layers %s, recurrent layers %s.",
        info.architecture,
        info.package,
        list(manager.memory_layer_ids),
        list(manager.recurrent_layer_ids),
    )
    client = _http_dreamer(model_runner, manager)
    def capture(rid, ids):
        result = client._call("/generate", dict(
            input_ids=ids, rid=rid, cache_salt=rid,
            sampling_params=dict(max_new_tokens=1, temperature=0)))
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
    manager.start_reply_capture(capture)
    if manager.sleeps:
        manager.start_sleeping(client)
    return manager


def _http_dreamer(model_runner: ModelRunner, manager) -> Any:
    """The sleep's dreamer: this server's HTTP API, at SGLANG_V17_SELF_URL or the server's own
    URL (the loopback address when it listens on every interface)."""
    from sglang.srt.v17.sleep import HttpDreamer

    server_args = model_runner.server_args
    url = envs.SGLANG_V17_SELF_URL.get() or server_args.url()
    tokenizer_path = server_args.tokenizer_path or model_runner.model_config.model_path
    logger.info(
        "V17 sleep: after %g s without a user request, through %s.",
        manager.settings.sleep_after,
        url,
    )
    return HttpDreamer(
        url=url,
        tokenizer_path=tokenizer_path,
        take_ballot=manager.take_ballot,
        ballot=manager.mod.Ballot,
        api_key=server_args.api_key,
        trust_remote_code=server_args.trust_remote_code,
    )


# ===== Scheduler and HTTP server =====


def _prompt_ids(req: Req) -> List[int]:
    # origin_input_ids carries per-picture pad values at picture positions;
    # the unpadded ids are the tokenizer's when the processor kept the length.
    ids = req.origin_input_ids
    if len(req.origin_input_ids_unpadded) == len(ids):
        ids = req.origin_input_ids_unpadded
    return list(ids)


def _vision_payload(items: list) -> Optional[Dict[str, torch.Tensor]]:
    """The processor tensors of a prompt's pictures in prompt order; None when a
    picture's features are not tensors here (e.g. a CUDA IPC transport)."""
    pixels: Dict[str, list] = {name: [] for name in _VISION_KEYS}
    grids: Dict[str, list] = {name: [] for name in _VISION_KEYS}
    for item in items:
        name = item.modality.name
        if name not in _VISION_KEYS:
            return None
        grid = item.model_specific_data.get(_VISION_KEYS[name][1])
        if not torch.is_tensor(item.feature) or not torch.is_tensor(grid):
            return None
        pixels[name].append(item.feature.reshape(-1, item.feature.shape[-1]))
        grids[name].append(grid.reshape(-1, 3))
    payload = {}
    for name, (pixel_key, grid_key) in _VISION_KEYS.items():
        if pixels[name]:
            payload[pixel_key] = torch.cat(pixels[name])
            payload[grid_key] = torch.cat(grids[name])
    return payload


def _mm_payload(req: Req) -> Optional[Dict[str, Any]]:
    """A request's multimodal inputs under the keys the manager reads."""
    inputs = req.multimodal_inputs
    if inputs is None:
        return None
    items = sorted(
        inputs.mm_items, key=lambda item: item.offsets[0][0] if item.offsets else 0
    )
    payload: Dict[str, Any] = {"multimodal_inputs": inputs}
    if inputs.mrope_positions is not None:
        payload["mrope_positions"] = inputs.mrope_positions
    for item in items:
        if item.has_cuda_ipc_proxy():
            item.reconstruct(torch.cuda.current_device())
    vision = _vision_payload(items)
    if vision is None:
        payload["owners"] = []
        payload["media_features"] = []
        for item in items:
            value = item.feature if torch.is_tensor(item.feature) else item.precomputed_embeddings
            if not torch.is_tensor(value):
                raise ValueError("V17 cannot archive an input media item with no processor tensor or embeddings")
            spans = list(item.offsets or ())
            # Preserve the exact tensor presented by the processor, including padded
            # audio clips and their shape when the backend supplies a clip tensor.
            payload["owners"].append((bytes(item.identity or b""), spans))
            payload["media_features"].append(value)
        payload["kinds"] = _item_kinds(len(_prompt_ids(req)), items)
    else:
        payload.update(vision)
    return payload


def _item_kinds(count: int, items: list) -> List[int]:
    """The kind of every prompt token (the HF core's: 0 text, 1 image, 2 video, 3 audio) by the
    modality of the item whose offsets (inclusive) hold it."""
    kinds = [0] * count
    for item in items:
        kind = _KINDS[item.modality.name]
        for first, last in item.offsets or ():
            kinds[max(first, 0) : min(last + 1, count)] = [kind] * (
                min(last + 1, count) - max(first, 0)
            )
    return kinds


def _item_name(item) -> bytes:
    if item.identity is not None:
        return bytes(item.identity)
    if item.hash is not None:
        return b"hash:%d" % item.hash
    raise ValueError("a picture has neither tensors nor an identity")


def on_request_queued(req: Req) -> None:
    """A request entered the waiting queue (also after a retraction)."""
    manager = _state.manager
    if manager is None:
        return
    if req.finished() or req.to_finish is not None:
        return
    manager.note_request(req.rid, live=True)
    writes = not req.rid.startswith(_NO_WRITE_RID_PREFIXES)
    try:
        params = req.sampling_params.custom_params or {}
        source = dict(params.get("v17_source") or {})
        if getattr(req, "v17_source_text", None) and "text" not in source:
            source["text"] = req.v17_source_text
        query = dict(params.get("v17_query") or {})
        if query:
            with manager.mod.EpisodicMemoryMixin.memory_query(manager.host, **query):
                pass
        if source:
            with manager.mod.EpisodicMemoryMixin.memory_source(manager.host, **source):
                pass
        if req.input_embeds is not None:
            # stored and recalled as a prompt of one-token pictures (the manager's _embedded)
            embeds = torch.as_tensor(req.input_embeds)
            view = manager.register_request(req.rid, None, {"embeds": embeds}, writes, source=source, query=query)
        else:
            view = manager.register_request(req.rid, _prompt_ids(req), _mm_payload(req), writes, source=source, query=query)
    except (ValueError, TypeError, KeyError) as error:
        manager.note_request(req.rid, live=False)
        req.set_finish_with_abort(str(error))
        return
    if view:
        # Preserve the user's native cache_salt and the existing LoRA/extra_key namespace.
        base = getattr(req, "_v17_base_extra_key", req.extra_key)
        req._v17_base_extra_key = base
        req.extra_key = (base or "") + "/v17-view/" + view
    with _lock:
        _state.registered_rids.add(req.rid)


def on_request_released(req: Req) -> None:
    """A request gave its rows back: finished, aborted or retracted."""
    manager = _state.manager
    if manager is None:
        return
    manager.note_request(req.rid, live=False)
    with _lock:
        if req.rid not in _state.registered_rids:
            return
        _state.registered_rids.discard(req.rid)
    completed = req.finished() and type(req.finished_reason).__name__ != "FINISH_ABORT"
    accepted = list(req.output_ids_through_stop) if completed and req.output_ids else None
    manager.release(req.rid, accepted_ids=accepted)


def mark_warmup_request(json_data: dict, info: Optional[V17Info]) -> None:
    """Give the start-up warm-up request of a V17 model a rid the scheduler
    registers without writes. Runs in the HTTP server process."""
    if info is None or not envs.SGLANG_V17_MEMORY.get():
        return
    if json_data.get("rid") is not None:
        return
    base = f"{WARMUP_RID_PREFIX}_{uuid.uuid4().hex}"
    batch = None
    for key in ("text", "input_ids"):
        value = json_data.get(key)
        if isinstance(value, list) and value and isinstance(value[0], (list, str)):
            batch = len(value)
    json_data["rid"] = base if batch is None else [f"{base}_{i}" for i in range(batch)]


# ===== ModelRunner.forward =====


def _is_plain_extend(forward_batch: ForwardBatch) -> bool:
    mode = forward_batch.forward_mode
    return mode.is_extend() and not mode.is_target_verify()


def _has_memory(forward_batch: ForwardBatch) -> bool:
    mode = forward_batch.forward_mode
    return mode.is_decode() or mode.is_extend()


def before_forward(manager: Optional[Any], forward_batch: ForwardBatch) -> None:
    """Before the forward and any CUDA graph replay; ``manager`` is the
    runner's own, so a draft runner's forwards pass None."""
    if manager is None or not _has_memory(forward_batch):
        return
    _state.live_batch = forward_batch
    _state.consumed_fields = (
        forward_batch.mamba_track_indices,
        forward_batch.mm_inputs,
    )
    _state.access.begin_forward()
    manager.begin_forward(forward_batch)


def extend_needs_eager(forward_batch: ForwardBatch) -> bool:
    """Whether this forward is an extend holding memory requests: its merges vote and recall
    on the host and hand over span states, which a fully captured prefill graph cannot
    replay, so it runs eagerly (other batches keep the graph)."""
    return _state.live_batch is not None and _is_plain_extend(forward_batch)


def states_ready(manager: Optional[Any], forward_batch: ForwardBatch) -> None:
    """After the deferred state clear / copy-on-write of an extend, before the
    recurrent layers read the pool."""
    if manager is None or _state.live_batch is None:
        return
    if _is_plain_extend(forward_batch):
        manager.states_ready(forward_batch)


def wants_second_pass(manager: Optional[Any], forward_batch: ForwardBatch) -> bool:
    """Whether the extend that just ran must run again with what it recalled."""
    if manager is None or _state.live_batch is None:
        return False
    if not _is_plain_extend(forward_batch):
        return False
    if not manager.wants_second_pass(forward_batch):
        return False
    # The first pass translated the track slots in place and dropped the
    # multimodal inputs once embedded; the second pass starts from both.
    forward_batch.mamba_track_indices, forward_batch.mm_inputs = _state.consumed_fields
    return True


def after_forward(manager: Optional[Any], forward_batch: ForwardBatch) -> None:
    """After the final pass of a forward `before_forward` opened."""
    if manager is None or _state.live_batch is None:
        return
    try:
        manager.end_forward(forward_batch)
    finally:
        _state.live_batch = None
        _state.consumed_fields = (None, None)


# ===== Attention layers =====


def merge(
    layer,
    q: torch.Tensor,
    o_local: torch.Tensor,
    lse_local: torch.Tensor,
    forward_batch: ForwardBatch,
    k: Optional[torch.Tensor] = None,
    v: Optional[torch.Tensor] = None,
) -> torch.Tensor:
    """Merge what the request recalls into a memory layer's local attention.

    q [T, H * D] as the backend got it, o_local [T, H * Dv], lse_local [T, H]
    in natural log; k / v are the forward's own keys and values. Returns the
    merged output in o_local's shape.
    """
    manager = _state.manager
    num_tokens = q.shape[0]
    heads = layer.tp_q_head_num
    writes_kv = False
    batch = forward_batch
    if _is_plain_extend(forward_batch):
        # The manager planned the extend on the live batch.
        if _state.live_batch is not None:
            batch = _state.live_batch
        writes_kv = k is not None and k.shape[0] == num_tokens
    merged = manager.merge(
        layer.layer_id,
        q.reshape(num_tokens, heads, layer.qk_head_dim),
        o_local.reshape(num_tokens, heads, layer.v_head_dim),
        lse_local.reshape(num_tokens, heads),
        batch,
        k=k.reshape(num_tokens, -1, layer.qk_head_dim) if writes_kv else None,
        v=v.reshape(num_tokens, -1, layer.v_head_dim) if writes_kv else None,
    )
    return merged.reshape(o_local.shape)


def attention_forward(
    backend, q, k, v, layer, forward_batch: ForwardBatch, save_kv_cache: bool, **kwargs
):
    """``backend.forward`` of a RadixAttention layer; at a memory layer, with
    the log-sum-exp and the merge of the recalled context.

    Decode and target-verify calls are captured into their CUDA graphs; an
    extend call must run eagerly (the eager region of a breakable prefill
    graph, or no graph).
    """
    if _state.manager is None:
        return backend.forward(q, k, v, layer, forward_batch, save_kv_cache, **kwargs)
    return _memory_attention_forward(
        backend, q, k, v, layer, forward_batch, save_kv_cache, **kwargs
    )


# torch.compile (--enable-torch-compile) runs this eagerly: the memory decides on the host.
@torch.compiler.disable
def _memory_attention_forward(
    backend, q, k, v, layer, forward_batch: ForwardBatch, save_kv_cache: bool, **kwargs
):
    if id(layer) not in _state.memory_layers or forward_batch.forward_mode.is_idle():
        return backend.forward(q, k, v, layer, forward_batch, save_kv_cache, **kwargs)
    result = backend.forward(
        q, k, v, layer, forward_batch, save_kv_cache, return_lse=True, **kwargs
    )
    if not isinstance(result, tuple):
        raise RuntimeError(
            f"{type(backend).__name__} returned no log-sum-exp for V17 memory "
            f"layer {layer.layer_id}; the V17 memory needs an attention backend "
            "that returns it (flashinfer, fa3, triton or Qwen4-Exp's sparse one)."
        )
    return merge(layer, q, result[0], result[1], forward_batch, k=k, v=v)


# ===== Recurrent layers =====


def span_starts(forward_batch: Optional[ForwardBatch] = None) -> Optional[torch.Tensor]:
    """Offsets [num_spans + 1] of the events the running extend writes, or
    None when it writes no state engrams. The manager planned them on the
    live batch, which is asked whatever copy a layer holds."""
    manager = _state.manager
    live = _state.live_batch
    if manager is None or live is None or not _is_plain_extend(live):
        return None
    return manager.span_starts(live)


def take_span_states(
    layer_id: int, states: torch.Tensor, log_decay: torch.Tensor
) -> None:
    """states [num_spans, heads, key_dim, value_dim] float32 (HF layout) and
    log_decay [num_spans, heads] of one recurrent layer."""
    _state.manager.take_span_states(layer_id, states, log_decay)


@torch.compiler.disable
def gdn_span_states(*, layer, **kernel_inputs) -> None:
    """Called after the Gated DeltaNet prefill kernel with what it was given.

    Inside a captured segment of a breakable prefill graph this ends the
    segment and records an eager call; eager code runs it at once.
    """
    if _state.manager is None or id(layer) not in _state.recurrent_layers:
        return
    _state.engine.gdn_span_states_eager(layer=layer, **kernel_inputs)


@torch.compiler.disable
def mamba2_span_states(*, mixer, **scan_inputs) -> None:
    """Called after the Mamba2 prefill scan with what it was given."""
    layer_id = _state.recurrent_layers.get(id(mixer))
    if layer_id is None:
        return
    starts = span_starts()
    if starts is None:
        return
    states, log_decay = _state.engine.mamba2_span_states(
        mixer=mixer, span_starts=starts, **scan_inputs
    )
    take_span_states(layer_id, states, log_decay)


@torch.compiler.disable
def with_reinstated_rows(
    has_initial_states: torch.Tensor, forward_batch: ForwardBatch
) -> torch.Tensor:
    """A Mamba2 prefill reads the pool state only of rows with a cached
    prefix; add the rows whose state the memory wrote for this forward."""
    access = _state.access
    if access is None or not access.written_rows:
        return has_initial_states
    rows = forward_batch.req_pool_indices[: has_initial_states.shape[0]]
    return has_initial_states | access.written_mask(rows)


def memory_operation(operation, payload):
    from .control import execute

    return execute(_state.manager, operation, payload)
