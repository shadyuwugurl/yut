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
"""Engine side of the V17 episodic memory.

`EngineAccess` is what the memory manager reads and writes in the engine: the
stored keys and values of a request, its recurrent state in the layout of the
HF implementation, and a snapshot of every per-request recurrent side state.
The span-state functions give, for the events an extend writes, the state
each leaves in a recurrent layer when read from zero.

State layouts. The HF engram state of a layer is [heads, key_dim, value_dim].
A Gated DeltaNet slot is [HV, Dv, Dk] (value by key): the last two axes are
swapped. A Mamba2 slot is [heads, head_dim, d_state] on both sides.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, FrozenSet, Optional, Set, Tuple

import msgspec
import torch
from torch import nn

from sglang.kernels.ops.mamba.triton_ops import mamba_chunk_scan_combined
from sglang.srt.configs.hybrid_arch import hybrid_gdn_config
from sglang.srt.layers.attention.mamba.mamba import MambaMixer2
from sglang.srt.layers.radix_attention import RadixAttention
from sglang.srt.layers.radix_linear_attention import RadixLinearAttention
from sglang.srt.layers.utils.common import get_layer_id
from sglang.srt.mem_cache.kv.decl import STATE_PART
from sglang.srt.mem_cache.ple_state_pool import NGRAM_PART, SHORT_CONV_PART
from sglang.srt.model_executor.runner_backend_utils.breakable_cuda_graph import (
    eager_on_graph,
)
from sglang.srt.runtime_context import (
    get_disagg,
    get_exec,
    get_parallel,
    max_speculative_num_draft_tokens,
)
from sglang.srt.v17 import hooks

if TYPE_CHECKING:
    from sglang.srt.model_executor.model_runner import ModelRunner

# Hardware layout of MXFP8 scale factors: one per 32 elements of a head.
_MXFP8_BLOCK = 32


# ===== Startup checks =====


def _returns_lse(backend) -> bool:
    """Whether every full-attention call of the backend honors ``return_lse``."""
    from sglang.srt.layers.attention.flashattention_backend import (
        FlashAttentionBackend,
    )
    from sglang.srt.layers.attention.flashinfer_backend import FlashInferAttnBackend
    from sglang.srt.layers.attention.hybrid_attn_backend import HybridAttnBackend
    from sglang.srt.layers.attention.hybrid_linear_attn_backend import (
        HybridLinearAttnBackend,
    )
    from sglang.srt.layers.attention.qwen_sparse_attn_backend import (
        QwenSparseAttnBackend,
    )
    from sglang.srt.layers.attention.triton_backend import TritonAttnBackend

    if isinstance(backend, HybridLinearAttnBackend):
        return _returns_lse(backend.full_attn_backend)
    if isinstance(backend, HybridAttnBackend):
        return _returns_lse(backend.prefill_backend) and _returns_lse(
            backend.decode_backend
        )
    # Exact types: trtllm_mha subclasses the FlashInfer backend and drops the LSE.
    return type(backend) in (
        FlashInferAttnBackend,
        FlashAttentionBackend,
        TritonAttnBackend,
        QwenSparseAttnBackend,
    )


def _lse_has_sinks(backend) -> bool:
    """Whether the backend's log-sum-exp counts the sink logit its output is normalized with."""
    from sglang.srt.layers.attention.hybrid_linear_attn_backend import (
        HybridLinearAttnBackend,
    )
    from sglang.srt.layers.attention.triton_backend import TritonAttnBackend

    if isinstance(backend, HybridLinearAttnBackend):
        return _lse_has_sinks(backend.full_attn_backend)
    return type(backend) is TritonAttnBackend


def _engine_problems(model_runner: ModelRunner) -> list[str]:
    problems = []
    parallel = get_parallel()
    if torch.device(model_runner.device).type != "cuda":
        problems.append(f"device {model_runner.device} (needs cuda)")
    if parallel.attn_tp_size != 1 or parallel.pp_size != 1:
        problems.append(
            f"attention TP {parallel.attn_tp_size} / PP {parallel.pp_size} "
            "(needs --tp-size 1 --pp-size 1)"
        )
    if parallel.attn_dp_enabled or parallel.attn_cp_size != 1 or parallel.dcp_enabled:
        problems.append("attention data or context parallelism is on (needs off)")
    if get_disagg().disaggregation_mode != "null":
        problems.append("PD disaggregation is on (needs --disaggregation-mode null)")
    if get_exec().dllm.dllm_algorithm is not None:
        problems.append("a diffusion LLM algorithm is set")
    kernel = get_exec().kernel
    if kernel.enable_nvidia_megakernel or kernel.enable_amd_monokernel:
        problems.append(
            "a whole-step megakernel replaces the decode forward and would skip "
            "the memory merge (drop --enable-nvidia-megakernel / "
            "--enable-amd-monokernel)"
        )
    if not _returns_lse(model_runner.attn_backend):
        problems.append(
            f"attention backend prefill={model_runner.prefill_attention_backend_str} "
            f"decode={model_runner.decode_attention_backend_str} does not return "
            "the log-sum-exp at this model's memory layers (needs "
            "--attention-backend flashinfer, fa3 or triton, or Qwen4-Exp's sparse "
            "backend)"
        )
    if model_runner.model_config.has_attention_sinks and not _lse_has_sinks(
        model_runner.attn_backend
    ):
        problems.append(
            "the model has learned attention sinks, and only the triton backend's "
            "log-sum-exp includes the sink logit (needs --attention-backend triton)"
        )
    return problems


def check_engine(model_runner: ModelRunner) -> None:
    """Fail at startup when the memory cannot work with the configured engine."""
    problems = _engine_problems(model_runner)
    if problems:
        raise RuntimeError(
            "The V17 episodic memory cannot run with this engine configuration: "
            + "; ".join(problems)
            + ". Change the listed settings, or set SGLANG_V17_MEMORY=0 to serve "
            "the checkpoint without memory."
        )


def decode_tokens_per_request(model_runner: ModelRunner) -> int:
    """Most tokens one request holds in a decode or target-verify step."""
    tokens = model_runner.decode_num_tokens_per_req()
    if model_runner.spec_algorithm.is_speculative():
        # Adaptive speculation widens a verify step up to the largest draft.
        tokens = max(tokens, max_speculative_num_draft_tokens() or 1)
    return tokens


# ===== Layer modules =====


class LayerModules(msgspec.Struct, frozen=True, kw_only=True):
    # id() of the RadixAttention modules that carry the memory.
    memory: FrozenSet[int]
    # id() of the RadixLinearAttention / MambaMixer2 modules -> global layer id.
    recurrent: Dict[int, int]


def resolve_layers(
    *,
    backbone: nn.Module,
    memory_layer_ids: Tuple[int, ...],
    recurrent_layer_ids: Tuple[int, ...],
) -> LayerModules:
    """The target model's modules behind the manager's layer ids."""
    memory: Dict[int, int] = {}
    recurrent: Dict[int, int] = {}
    for name, module in backbone.named_modules():
        if isinstance(module, RadixAttention):
            if module.layer_id in memory_layer_ids:
                memory[module.layer_id] = id(module)
        elif isinstance(module, RadixLinearAttention):
            if module.layer_id in recurrent_layer_ids:
                recurrent[id(module)] = module.layer_id
        elif isinstance(module, MambaMixer2):
            layer_id = get_layer_id(name)
            if layer_id in recurrent_layer_ids:
                recurrent[id(module)] = layer_id
    missing = sorted(set(memory_layer_ids) - set(memory)) + sorted(
        set(recurrent_layer_ids) - set(recurrent.values())
    )
    if missing:
        raise RuntimeError(
            f"The V17 memory names layers {missing} that are no attention, Gated "
            f"DeltaNet or Mamba2 layer of {type(backbone).__name__}."
        )
    return LayerModules(memory=frozenset(memory.values()), recurrent=recurrent)


# ===== Engine access =====


class _SlotTensor(msgspec.Struct, frozen=True, kw_only=True):
    """A pool tensor with one row per recurrent-state slot."""

    tensor: torch.Tensor
    slot_dim: int


class StateSnapshot(msgspec.Struct, frozen=True, kw_only=True):
    # Physical state slots, and their rows of every slot tensor.
    slots: Optional[torch.Tensor]
    states: Tuple[torch.Tensor, ...]
    # Rows of the QSA pending rings, and their content.
    ring_rows: Optional[torch.Tensor]
    rings: Tuple[torch.Tensor, ...]


def _slot_tensors(kv_pool) -> Tuple[_SlotTensor, ...]:
    """Every per-slot recurrent side state a forward advances: convolution
    windows, the recurrent state, and Qwen4-Exp's PLE window and n-gram context."""
    router = kv_pool.layer_router
    tensors = []
    state_view = router.part_view(STATE_PART)
    if state_view is not None:
        cache = state_view.mamba_cache
        tensors += [_SlotTensor(tensor=conv, slot_dim=1) for conv in cache.conv]
        tensors.append(_SlotTensor(tensor=cache.temporal, slot_dim=1))
    short_conv = router.part_view(SHORT_CONV_PART)
    if short_conv is not None:
        tensors.append(_SlotTensor(tensor=short_conv.conv_state, slot_dim=1))
    ngram = router.part_view(NGRAM_PART)
    if ngram is not None:
        tensors.append(_SlotTensor(tensor=ngram.context, slot_dim=0))
    return tuple(entry for entry in tensors if entry.tensor.numel() > 0)


def _ring_tensors(kv_pool) -> Tuple[Tuple[torch.Tensor, ...], int]:
    """Qwen4-Exp's pending index-key and RoPE rings, and the rows a request owns."""
    from sglang.srt.mem_cache.qsa_kv_pool import QSATokenToKVPool

    if not isinstance(kv_pool, QSATokenToKVPool):
        return (), 0
    rings = (*kv_pool.qsa_key_state_buffer_pool, kv_pool.qsa_rope_position_buffer)
    return rings, kv_pool.qsa_compress_ratio


class EngineAccess:
    """What the V17 memory manager needs from the engine, so that the manager
    imports nothing of SGLang. Request rows are ``req_pool_idx`` values."""

    def __init__(
        self,
        *,
        backbone: nn.Module,
        embed_tokens: nn.Module,
        attention_layers: Dict[int, RadixAttention],
        req_to_token_pool,
        kv_pool,
        runner_ids,
        transposed_state: bool,
        kv_dtype: torch.dtype,
        model_dtype: torch.dtype,
        page_size: int,
        is_speculative: bool,
        max_running_requests: int,
    ):
        self.backbone = backbone
        self.kv_dtype = kv_dtype
        self.model_dtype = model_dtype
        self.page_size = page_size
        self.is_speculative = is_speculative
        self.max_running_requests = max_running_requests
        self.device = req_to_token_pool.req_to_token.device
        # Requests that can run at once: the rows of req_to_token but its padding row 0.
        self.num_running_requests = req_to_token_pool.size
        # Rows whose recurrent state the memory wrote since `begin_forward`.
        self.written_rows: Set[int] = set()
        self._embed_tokens = embed_tokens
        self._attention_layers = attention_layers
        self._req_to_token_pool = req_to_token_pool
        self._kv_pool = kv_pool
        self._runner_ids = runner_ids
        self._transposed_state = transposed_state
        self._state_ids = (
            runner_ids.state_ids(req_to_token_pool.state_sub_pool)
            if req_to_token_pool.holds_state_slots
            else None
        )
        self._slot_tensors = _slot_tensors(kv_pool)
        self._rings, self._ring_rows_per_request = _ring_tensors(kv_pool)

    # ----- keys and values -----

    def key_value(
        self, layer_id: int, req_pool_idx: int, start: int, end: int
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        """Stored keys and values [end - start, kv_heads, dim] of a request's
        token range, float32 with the KV scales applied; keys as the pool holds
        them (after the rotary embedding)."""
        kv_layer = self._kv_pool.layer_router.read(layer_id)
        virtual_ids = self._req_to_token_pool.req_to_token[req_pool_idx, start:end]
        ids = self._runner_ids.ids_in(kv_layer.route.sub_pool, virtual_ids).long()
        scaled = _block_scaled_key_value(kv_layer, ids, layer_id)
        if scaled is not None:
            return scaled
        keys, values = kv_layer.kv()
        layer = self._attention_layers[layer_id]
        return (
            _descaled(keys[ids], layer.k_scale_float),
            _descaled(values[ids], layer.v_scale_float),
        )

    def embed(self, input_ids: torch.Tensor) -> torch.Tensor:
        return self._embed_tokens(input_ids)

    # ----- recurrent state -----

    def _state_slots(self, req_pool_indices: torch.Tensor) -> torch.Tensor:
        """Physical state slots of request rows."""
        slots = self._req_to_token_pool.get_mamba_indices(req_pool_indices)
        return self._state_ids.ids(slots).long()

    def _slot_state(self, layer_id: int, req_pool_idx: int) -> torch.Tensor:
        """View of one slot's state at a layer, in the pool's layout and dtype."""
        layer = self._kv_pool.layer_router.read(layer_id, STATE_PART)
        temporal = layer.view.mamba2_layer_cache(layer.view_layer_id).temporal
        rows = torch.tensor([req_pool_idx], device=self.device)
        return temporal[int(self._state_slots(rows)[0])]

    def _swap_layout(self, state: torch.Tensor) -> torch.Tensor:
        """Between the pool's layout and the HF one; its own inverse."""
        return state.transpose(-1, -2) if self._transposed_state else state

    def state(self, layer_id: int, req_pool_idx: int) -> torch.Tensor:
        """The request's recurrent state at a layer, [heads, key_dim, value_dim]
        float32. A view of the pool only when the pool is float32; write with
        `set_state`."""
        return self._swap_layout(self._slot_state(layer_id, req_pool_idx)).to(
            torch.float32
        )

    def set_state(self, layer_id: int, req_pool_idx: int, state: torch.Tensor) -> None:
        self._slot_state(layer_id, req_pool_idx).copy_(self._swap_layout(state))
        self.written_rows.add(int(req_pool_idx))

    def compose_state(
        self,
        layer_id: int,
        req_pool_idx: int,
        state: torch.Tensor,
        log_decay: torch.Tensor,
    ) -> None:
        """S <- exp(log_decay) S + state, per head, on the request's slot."""
        slot = self._slot_state(layer_id, req_pool_idx)
        decay = log_decay.to(device=slot.device, dtype=torch.float32).exp()
        added = self._swap_layout(state).to(device=slot.device, dtype=torch.float32)
        slot.copy_(slot.to(torch.float32) * decay[:, None, None] + added)
        self.written_rows.add(int(req_pool_idx))

    def begin_forward(self) -> None:
        self.written_rows = set()

    def written_mask(self, req_pool_indices: torch.Tensor) -> torch.Tensor:
        written = torch.tensor(
            sorted(self.written_rows),
            device=req_pool_indices.device,
            dtype=req_pool_indices.dtype,
        )
        return torch.isin(req_pool_indices, written)

    # ----- snapshot of the per-request side states -----

    def snapshot_states(self, req_pool_indices: torch.Tensor) -> StateSnapshot:
        """Copy every recurrent side state of the requests' slots."""
        rows = req_pool_indices.to(self.device)
        slots = None
        states: Tuple[torch.Tensor, ...] = ()
        if self._state_ids is not None:
            slots = self._state_slots(rows)
            states = tuple(
                entry.tensor.index_select(entry.slot_dim, slots)
                for entry in self._slot_tensors
            )
        ring_rows = None
        rings: Tuple[torch.Tensor, ...] = ()
        if self._rings:
            # A request owns rows [idx * ratio, (idx + 1) * ratio) of each ring.
            offsets = torch.arange(self._ring_rows_per_request, device=self.device)
            ring_rows = (
                rows.long()[:, None] * self._ring_rows_per_request + offsets
            ).reshape(-1)
            rings = tuple(ring.index_select(0, ring_rows) for ring in self._rings)
        return StateSnapshot(
            slots=slots, states=states, ring_rows=ring_rows, rings=rings
        )

    def restore_states(self, snapshot: StateSnapshot) -> None:
        for entry, saved in zip(self._slot_tensors, snapshot.states):
            entry.tensor.index_copy_(entry.slot_dim, snapshot.slots, saved)
        for ring, saved in zip(self._rings, snapshot.rings):
            ring.index_copy_(0, snapshot.ring_rows, saved)


def _descaled(codes: torch.Tensor, scale: Optional[float]) -> torch.Tensor:
    values = codes.to(torch.float32)
    return values if scale is None else values * scale


def _block_scaled_key_value(
    kv_layer, ids: torch.Tensor, layer_id: int
) -> Optional[Tuple[torch.Tensor, torch.Tensor]]:
    """Keys and values [tokens, kv_heads, dim] float32 of the token ids from a pool that keeps
    a scale per block beside its codes (mxfp8, nvfp4, fp4_mx_block16), as its attention reads
    them; None for any other pool."""
    from sglang.srt.mem_cache.memory_pool import (
        MHATokenToKVPool,
        MHATokenToKVPoolMXFP8,
    )

    view, index = kv_layer.view, kv_layer.view_layer_id
    if isinstance(view, MHATokenToKVPoolMXFP8):
        keys, values = view.get_kv_buffer(index)
        k_scales, v_scales = view.get_kv_scale_buffer(index)
        return (
            _mxfp8_values(keys[ids], _token_scales(k_scales, ids, view.page_size)),
            _mxfp8_values(values[ids], _token_scales(v_scales, ids, view.page_size)),
        )
    if isinstance(view, MHATokenToKVPool) and view.is_quantized_kv_cache:
        keys, values, k_scales, v_scales = view.get_raw_kv_buffer(index)
        # the quant method's global scales are indexed by the model's layer id
        k, v = view.quant_method.dequantize_prev_kv(
            keys[ids], k_scales[ids], values[ids], v_scales[ids], layer_id
        )
        return k.to(torch.float32), v.to(torch.float32)
    return None


def _token_scales(scales: torch.Tensor, ids: torch.Tensor, page_size: int) -> torch.Tensor:
    """MXFP8 scale factors [tokens, kv_heads, dim / 32] of token ids: flat per slot, or (page
    size 128) FA4's interleaved atoms [pages, kv_heads, 32, 4, dim / 32], a token at page
    offset t at [page, :, t % 32, t // 32]."""
    if scales.dim() == 3:
        return scales[ids]
    offsets = ids % page_size
    return scales[ids // page_size, :, offsets % _MXFP8_BLOCK, offsets // _MXFP8_BLOCK]


def _mxfp8_values(codes: torch.Tensor, scales: torch.Tensor) -> torch.Tensor:
    factors = scales.to(torch.float32).repeat_interleave(_MXFP8_BLOCK, dim=-1)
    return codes.to(torch.float32) * factors[..., : codes.shape[-1]]


def _check_token_major(kv_pool, attention_layers: Dict[int, RadixAttention]) -> None:
    for layer_id in attention_layers:
        keys, _ = kv_pool.layer_router.layer(layer_id).kv()
        if keys.dim() != 3:
            raise RuntimeError(
                "The V17 memory reads stored keys and values back by token id and "
                f"needs the token-major KV layout; layer {layer_id} keeps "
                f"{tuple(keys.shape)} (unset SGLANG_USE_HND_KVCACHE and "
                "SGLANG_AITER_KV_CACHE_LAYOUT)."
            )


def build_engine_access(model_runner: ModelRunner) -> EngineAccess:
    """Reads the runner's collaborators; the runner itself is not kept."""
    from sglang.srt.model_executor.runner.prefill_cuda_graph_runner import (
        _resolve_transformer_layer_model,
    )

    backbone = _resolve_transformer_layer_model(model_runner.model)
    attention_layers = {
        module.layer_id: module
        for module in backbone.modules()
        if isinstance(module, RadixAttention)
    }
    _check_token_major(model_runner.token_to_kv_pool, attention_layers)
    return EngineAccess(
        backbone=backbone,
        embed_tokens=model_runner.model.get_input_embeddings(),
        attention_layers=attention_layers,
        req_to_token_pool=model_runner.req_to_token_pool,
        kv_pool=model_runner.token_to_kv_pool,
        runner_ids=model_runner.runner_ids,
        transposed_state=hybrid_gdn_config(model_runner.model_config) is not None,
        kv_dtype=model_runner.kv_cache_dtype,
        model_dtype=model_runner.dtype,
        page_size=model_runner.page_size,
        is_speculative=model_runner.spec_algorithm.is_speculative(),
        max_running_requests=model_runner.max_running_requests,
    )


# ===== Span states: what each event leaves in a recurrent layer from zero =====


def _span_sums(values: torch.Tensor, span_starts: torch.Tensor) -> torch.Tensor:
    """values [tokens, heads] summed over each span -> [num_spans, heads]."""
    num_spans = span_starts.numel() - 1
    span_ids = torch.repeat_interleave(
        torch.arange(num_spans, device=values.device), span_starts.diff().long()
    )
    sums = values.new_zeros((num_spans, values.shape[1]))
    return sums.index_add_(0, span_ids, values)


def _span_tokens(span_starts: torch.Tensor, available: int) -> int:
    num_tokens = int(span_starts[-1])
    if num_tokens > available:
        raise RuntimeError(
            f"V17 memory: the spans cover {num_tokens} tokens but the recurrent "
            f"layer read {available}."
        )
    return num_tokens


def gdn_span_states(
    *,
    kernel_dispatcher,
    query: torch.Tensor,
    key: torch.Tensor,
    value: torch.Tensor,
    g: torch.Tensor,
    beta: torch.Tensor,
    ssm_states: torch.Tensor,
    cache_indices: torch.Tensor,
    span_starts: torch.Tensor,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """One more Gated DeltaNet prefill from zero states, the spans as sequences.

    query / key / value [1, T, heads, dim] and g / beta [1, T, HV] are the
    tensors the layer's own kernel call got (after the convolution, before
    the kernel's key normalisation); ssm_states and cache_indices, the layer's
    state pool and slots, only give the scratch pool its shape and dtypes.
    Returns the states [num_spans, HV, Dk, Dv] float32 and the log-decays
    [num_spans, HV].
    """
    span_starts = span_starts.to(device=query.device, dtype=torch.int32)
    num_spans = span_starts.numel() - 1
    num_tokens = _span_tokens(span_starts, query.shape[1])
    # Row 0 is the padding sink of a state pool; span i reads and writes row i + 1.
    scratch = torch.zeros(
        (num_spans + 1, *ssm_states.shape[1:]),
        dtype=ssm_states.dtype,
        device=query.device,
    )
    slots = torch.arange(
        1, num_spans + 1, dtype=cache_indices.dtype, device=query.device
    )
    kernel_dispatcher.extend(
        q=query[:, :num_tokens],
        k=key[:, :num_tokens],
        v=value[:, :num_tokens],
        g=g[:, :num_tokens],
        beta=beta[:, :num_tokens],
        ssm_states=scratch,
        cache_indices=slots,
        query_start_loc=span_starts,
    )
    states = scratch[1:].transpose(-1, -2).to(torch.float32)
    log_decay = _span_sums(g[0, :num_tokens].to(torch.float32), span_starts)
    return states, log_decay


@eager_on_graph
def gdn_span_states_eager(*, layer: RadixLinearAttention, **kernel_inputs) -> None:
    """Run `gdn_span_states` for the extend now running and hand the result
    to the manager; nothing when the extend writes no state engrams."""
    span_starts = hooks.span_starts()
    if span_starts is None:
        return
    states, log_decay = gdn_span_states(span_starts=span_starts, **kernel_inputs)
    hooks.take_span_states(layer.layer_id, states, log_decay)


def mamba2_span_states(
    *,
    mixer: MambaMixer2,
    x: torch.Tensor,
    dt: torch.Tensor,
    B: torch.Tensor,
    C: torch.Tensor,
    chunk_size: int,
    state_dtype: torch.dtype,
    span_starts: torch.Tensor,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """One more Mamba2 prefill scan from zero states, the spans as sequences.

    x [T, heads * head_dim], dt [T, heads] and B / C [T, groups * d_state] are
    the prefill rows of the layer's own scan (after the convolution). Returns
    the states [num_spans, heads, head_dim, d_state] float32 and the
    log-decays [num_spans, heads], the sums of dt * A.
    """
    span_starts = span_starts.to(device=x.device, dtype=torch.int32)
    num_spans = span_starts.numel() - 1
    num_tokens = _span_tokens(span_starts, x.shape[0])
    heads = dt.shape[-1]
    x = x[:num_tokens].view(1, num_tokens, heads, mixer.head_dim)
    dt = dt[:num_tokens].unsqueeze(0)
    span_ids = torch.repeat_interleave(
        torch.arange(num_spans, dtype=torch.int32, device=x.device),
        span_starts.diff().long(),
    )
    states = mamba_chunk_scan_combined(
        x,
        dt,
        mixer.A,
        B[:num_tokens].view(1, num_tokens, -1, mixer.ssm_state_size),
        C[:num_tokens].view(1, num_tokens, -1, mixer.ssm_state_size),
        chunk_size=chunk_size,
        D=mixer.D,
        z=None,
        dt_bias=mixer.dt_bias,
        seq_idx=span_ids.unsqueeze(0),
        cu_seqlens=span_starts,
        initial_states=None,
        return_varlen_states=True,
        return_final_states=False,
        dt_softplus=True,
        dt_limit=(0.0, float("inf")),
        # The scan writes its output here; the layer's own output is untouched.
        out=torch.empty(x.shape, dtype=x.dtype, device=x.device),
        state_dtype=state_dtype,
    )
    steps = torch.nn.functional.softplus(
        dt[0].to(torch.float32) + mixer.dt_bias.to(torch.float32)
    )
    log_decay = _span_sums(steps * mixer.A.to(torch.float32), span_starts)
    return states.to(torch.float32), log_decay
