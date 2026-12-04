"""Triton kernels of the decode-step merge (CUDA): a step's queries attend their slot's far context,
and the result is merged into the local attention by log-sum-exp, in place, in two launches per
memory layer.

Stage 1 (`_partials_kernel`, grid rows * KV x splits): each program turns its block of queries by
the slot's shift, then attends one stretch of SPLIT far tokens, and stores the stretch's running
maximum, sum and weighted values.  Stage 2 (`_combine_kernel`, grid rows * KV) folds the local
attention and every stretch into one softmax and writes the output over the local one; a row whose
slot is off is never written.  Static shapes and no host sync: both are captured into CUDA graphs.
Every runtime integer is left unspecialized, so the variant compiled before capture is the one a
graph replays.
"""

from __future__ import annotations

import torch

# Far tokens per program of stage 1. Measured on an RTX PRO 6000 (12 layers, 2 KV heads, d 256, 4
# tokens a row) with the split-K kernel these replace: 1024 took 2.0 ms a step, 256 took 1.4 ms.
SPLIT = 256
BLOCK_N = 64
# Shared memory of stage 1 above sm_120's 101376 B a program: 64 query rows of 256 dims with
# 64-token tiles need 106752 B (measured); half the tile fits.
TILE_LIMIT = 32 * 256

try:
    import triton
    import triton.language as tl
except ImportError:
    triton = None


if triton is not None:

    @triton.jit(
        do_not_specialize=[
            "layer", "n_tok", "n_q", "scale",
            "stride_qt", "stride_qh", "stride_kl", "stride_kb", "stride_kn",
            "stride_bl", "stride_bb", "stride_ll", "stride_cl", "stride_cb",
            "stride_ab", "stride_as", "stride_aq", "stride_mb", "stride_ms",
        ]
    )  # fmt: skip
    def _partials_kernel(
        q_ptr, k_ptr, v_ptr, bias_ptr, len_ptr, cos_ptr, sin_ptr,
        slot_ptr, row_on_ptr, slot_on_ptr, acc_ptr, m_ptr, l_ptr,
        layer, n_tok, n_q, scale,
        stride_qt, stride_qh, stride_kl, stride_kb, stride_kn,
        stride_bl, stride_bb, stride_ll, stride_cl, stride_cb,
        stride_ab, stride_as, stride_aq, stride_mb, stride_ms,
        SPLIT: tl.constexpr, KV: tl.constexpr, G: tl.constexpr, D: tl.constexpr,
        HALF: tl.constexpr, BLOCK_Q: tl.constexpr, BLOCK_N: tl.constexpr,
    ):  # fmt: skip
        bk = tl.program_id(0)
        sp = tl.program_id(1)
        row = bk // KV
        kv = bk % KV
        slot = tl.load(slot_ptr + row)
        on = tl.load(row_on_ptr + row) * tl.load(slot_on_ptr + slot)
        src = slot * KV + kv
        length = tl.load(len_ptr + layer * stride_ll + src)
        start = sp * SPLIT
        end = tl.where(on > 0, tl.minimum(start + SPLIT, length), start)
        offs_q = tl.arange(0, BLOCK_Q)
        offs_d = tl.arange(0, D)
        qmask = offs_q < n_q
        m_i = tl.full([BLOCK_Q], float("-inf"), tl.float32)
        l_i = tl.zeros([BLOCK_Q], tl.float32)
        acc = tl.zeros([BLOCK_Q, D], tl.float32)
        if start < end:
            # query qi of the program is token qi // G of the row, head kv * G + qi % G
            token = row * n_tok + offs_q // G
            head = kv * G + offs_q % G
            q_rows = token * stride_qt + head * stride_qh
            q = tl.load(
                q_ptr + q_rows[:, None] + offs_d[None, :], mask=qmask[:, None], other=0.0
            ).to(tl.float32)
            if HALF > 0:
                # dims [0, HALF) turn with [HALF, 2 HALF) by the slot's shift; the rest stay
                lo = offs_d < HALF
                hi = (offs_d >= HALF) & (offs_d < 2 * HALF)
                pair = tl.where(lo, offs_d, tl.where(hi, offs_d - HALF, 0))
                trig = layer * stride_cl + src * stride_cb + pair
                cos = tl.load(cos_ptr + trig, mask=lo | hi, other=1.0)
                sin = tl.load(sin_ptr + trig, mask=lo | hi, other=0.0)
                partner = tl.where(lo, offs_d + HALF, tl.where(hi, offs_d - HALF, offs_d))
                other = tl.load(
                    q_ptr + q_rows[:, None] + partner[None, :],
                    mask=qmask[:, None],
                    other=0.0,
                ).to(tl.float32)
                q = q * cos[None, :] + other * tl.where(lo, -sin, sin)[None, :]
            q = q.to(k_ptr.dtype.element_ty)
            base = layer * stride_kl + src * stride_kb
            for n0 in range(start, end, BLOCK_N):
                offs_n = n0 + tl.arange(0, BLOCK_N)
                nmask = offs_n < end
                rows = base + offs_n[:, None] * stride_kn + offs_d[None, :]
                k = tl.load(k_ptr + rows, mask=nmask[:, None], other=0.0)
                s = tl.dot(q, tl.trans(k)) * scale
                b = tl.load(
                    bias_ptr + layer * stride_bl + src * stride_bb + offs_n,
                    mask=nmask,
                    other=float("-inf"),
                )
                s = s + b[None, :]
                m_new = tl.maximum(m_i, tl.max(s, 1))
                m_use = tl.where(m_new == float("-inf"), 0.0, m_new)
                alpha = tl.exp(m_i - m_use)
                p = tl.exp(s - m_use[:, None])
                l_i = l_i * alpha + tl.sum(p, 1)
                v = tl.load(v_ptr + rows, mask=nmask[:, None], other=0.0)
                acc = acc * alpha[:, None] + tl.dot(p.to(v.dtype), v)
                m_i = m_new
        part = bk * stride_ab + sp * stride_as
        tl.store(
            acc_ptr + part + offs_q[:, None] * stride_aq + offs_d[None, :],
            acc,
            mask=qmask[:, None],
        )
        tl.store(m_ptr + bk * stride_mb + sp * stride_ms + offs_q, m_i, mask=qmask)
        tl.store(l_ptr + bk * stride_mb + sp * stride_ms + offs_q, l_i, mask=qmask)

    @triton.jit(
        do_not_specialize=[
            "n_tok", "n_q", "n_parts", "stride_ot", "stride_oh", "stride_lt", "stride_lh",
            "stride_ab", "stride_as", "stride_aq", "stride_mb", "stride_ms",
        ]
    )  # fmt: skip
    def _combine_kernel(
        o_ptr, lse_ptr, slot_ptr, row_on_ptr, slot_on_ptr, acc_ptr, m_ptr, l_ptr,
        n_tok, n_q, n_parts, stride_ot, stride_oh, stride_lt, stride_lh,
        stride_ab, stride_as, stride_aq, stride_mb, stride_ms,
        KV: tl.constexpr, G: tl.constexpr, D: tl.constexpr, BLOCK_Q: tl.constexpr,
    ):  # fmt: skip
        bk = tl.program_id(0)
        row = bk // KV
        kv = bk % KV
        slot = tl.load(slot_ptr + row)
        on = tl.load(row_on_ptr + row) * tl.load(slot_on_ptr + slot)
        if on > 0:
            offs_q = tl.arange(0, BLOCK_Q)
            offs_d = tl.arange(0, D)
            qmask = offs_q < n_q
            token = row * n_tok + offs_q // G
            head = kv * G + offs_q % G
            lse = tl.load(
                lse_ptr + token * stride_lt + head * stride_lh,
                mask=qmask,
                other=float("-inf"),
            ).to(tl.float32)
            top = lse
            for sp in range(0, n_parts):
                m = tl.load(
                    m_ptr + bk * stride_mb + sp * stride_ms + offs_q,
                    mask=qmask,
                    other=float("-inf"),
                )
                top = tl.maximum(top, m)
            top = tl.where(top == float("-inf"), 0.0, top)
            o_rows = token * stride_ot + head * stride_oh
            local = tl.load(
                o_ptr + o_rows[:, None] + offs_d[None, :], mask=qmask[:, None], other=0.0
            ).to(tl.float32)
            weight = tl.exp(lse - top)
            total = weight
            acc = local * weight[:, None]
            for sp in range(0, n_parts):
                m = tl.load(
                    m_ptr + bk * stride_mb + sp * stride_ms + offs_q,
                    mask=qmask,
                    other=float("-inf"),
                )
                l = tl.load(
                    l_ptr + bk * stride_mb + sp * stride_ms + offs_q, mask=qmask, other=0.0
                )
                a = tl.load(
                    acc_ptr
                    + bk * stride_ab
                    + sp * stride_as
                    + offs_q[:, None] * stride_aq
                    + offs_d[None, :],
                    mask=qmask[:, None],
                    other=0.0,
                )
                weight = tl.exp(m - top)
                total += l * weight
                acc += a * weight[:, None]
            out = tl.where((total > 0)[:, None], acc / total[:, None], local)
            tl.store(
                o_ptr + o_rows[:, None] + offs_d[None, :],
                out.to(o_ptr.dtype.element_ty),
                mask=qmask[:, None],
            )


if triton is not None:

    @triton.jit(
        do_not_specialize=[
            "n_q", "n_keys", "scale", "stride_qk", "stride_qq", "stride_ok", "stride_oq",
            "stride_lk", "stride_kk", "stride_kn", "stride_vk", "stride_vn", "stride_bk",
        ]
    )  # fmt: skip
    def _part_kernel(
        q_ptr, o_ptr, lse_ptr, k_ptr, v_ptr, bias_ptr, out_ptr, lse_out_ptr,
        n_q, n_keys, scale, stride_qk, stride_qq, stride_ok, stride_oq, stride_lk,
        stride_kk, stride_kn, stride_vk, stride_vn, stride_bk,
        D: tl.constexpr, BLOCK_Q: tl.constexpr, BLOCK_N: tl.constexpr,
    ):  # fmt: skip
        blk = tl.program_id(0)
        kv = tl.program_id(1)
        offs_q = blk * BLOCK_Q + tl.arange(0, BLOCK_Q)
        offs_d = tl.arange(0, D)
        qmask = offs_q < n_q
        q = tl.load(
            q_ptr + kv * stride_qk + offs_q[:, None] * stride_qq + offs_d[None, :],
            mask=qmask[:, None],
            other=0.0,
        ).to(k_ptr.dtype.element_ty)
        m_i = tl.full([BLOCK_Q], float("-inf"), tl.float32)
        l_i = tl.zeros([BLOCK_Q], tl.float32)
        acc = tl.zeros([BLOCK_Q, D], tl.float32)
        for n0 in range(0, n_keys, BLOCK_N):
            offs_n = n0 + tl.arange(0, BLOCK_N)
            nmask = offs_n < n_keys
            k = tl.load(
                k_ptr + kv * stride_kk + offs_n[:, None] * stride_kn + offs_d[None, :],
                mask=nmask[:, None],
                other=0.0,
            )
            s = tl.dot(q, tl.trans(k)) * scale
            b = tl.load(bias_ptr + kv * stride_bk + offs_n, mask=nmask, other=float("-inf"))
            s = s + b[None, :]
            m_new = tl.maximum(m_i, tl.max(s, 1))
            m_use = tl.where(m_new == float("-inf"), 0.0, m_new)
            alpha = tl.exp(m_i - m_use)
            p = tl.exp(s - m_use[:, None])
            l_i = l_i * alpha + tl.sum(p, 1)
            v = tl.load(
                v_ptr + kv * stride_vk + offs_n[:, None] * stride_vn + offs_d[None, :],
                mask=nmask[:, None],
                other=0.0,
            ).to(k_ptr.dtype.element_ty)
            acc = acc * alpha[:, None] + tl.dot(p.to(v.dtype), v)
            m_i = m_new
        # the local attention (or the parts merged before) and this part, as one softmax
        o_rows = kv * stride_ok + offs_q[:, None] * stride_oq + offs_d[None, :]
        local = tl.load(o_ptr + o_rows, mask=qmask[:, None], other=0.0)
        lse = tl.load(lse_ptr + kv * stride_lk + offs_q, mask=qmask, other=float("-inf"))
        top = tl.maximum(lse, m_i)
        top = tl.where(top == float("-inf"), 0.0, top)
        w_local = tl.exp(lse - top)
        w_part = tl.exp(m_i - top)
        total = w_local + l_i * w_part
        merged = local * w_local[:, None] + acc * w_part[:, None]
        out = tl.where((total > 0)[:, None], merged / total[:, None], local)
        lse_out = tl.where(total > 0, top + tl.log(total), lse)
        tl.store(out_ptr + o_rows, out, mask=qmask[:, None])
        tl.store(lse_out_ptr + kv * stride_lk + offs_q, lse_out, mask=qmask)


def merge_part(*, queries, out, lse, keys, values, valid, scale: float):
    """One part (a far context) of a prefill merged into `out` and `lse`:
    queries [KV, Q, d] float32 at the positions the part's keys were placed behind, out [KV, Q,
    d] and lse [KV, Q] float32 (the local attention, or what earlier parts made of it), keys and
    values [KV, L, d], valid [KV, L] bool.  Returns the merged out and lse (new tensors); queries
    and values meet the keys in the keys' dtype, with float32 sums."""
    KV, n_q, dim = queries.shape
    n_keys = keys.shape[1]
    bias = torch.zeros(valid.shape, dtype=torch.float32, device=valid.device)
    bias.masked_fill_(~valid, float("-inf"))
    merged = torch.empty_like(out)
    merged_lse = torch.empty_like(lse)
    block_q = 64
    block_n = BLOCK_N if block_q * dim <= TILE_LIMIT else BLOCK_N // 2
    _part_kernel[(triton.cdiv(n_q, block_q), KV)](
        queries, out, lse, keys, values, bias, merged, merged_lse,
        n_q, n_keys, scale, queries.stride(0), queries.stride(1), out.stride(0), out.stride(1),
        lse.stride(0), keys.stride(0), keys.stride(1), values.stride(0), values.stride(1),
        bias.stride(0),
        D=dim, BLOCK_Q=block_q, BLOCK_N=block_n, num_warps=8, num_stages=2,
    )  # fmt: skip
    return merged, merged_lse


def splits_of(far_cap: int) -> int:
    """Stretches of stage 1: SPLIT far tokens each."""
    return -(-far_cap // SPLIT)


def step_merge(
    *,
    q,
    o_local,
    lse_local,
    buffers,
    layer: int,
    rows: int,
    groups: int,
    half: int,
    far_cap: int,
    scale: float,
    acc,
    m,
    l,
) -> None:
    """Merge a step's far context into o_local, in place.

    q, o_local [rows * tokens, heads, d] (the model dtype, last dim contiguous), lse_local [rows *
    tokens, heads] float32; buffers: the manager's static step buffers (all layers; `layer`
    picks one); acc [rows * KV, splits, groups * tokens, d], m, l [rows * KV, splits, groups *
    tokens] float32 scratch of stage 1.
    """
    total, heads, dim = q.shape
    KV = heads // groups
    n_tok = total // rows
    n_q = groups * n_tok
    block_q = max(16, triton.next_power_of_2(n_q))
    block_n = BLOCK_N if block_q * dim <= TILE_LIMIT else BLOCK_N // 2
    n_parts = splits_of(far_cap)
    b = buffers
    _partials_kernel[(rows * KV, n_parts)](
        q, b.far_k, b.far_v, b.far_bias, b.far_len, b.q_cos, b.q_sin,
        b.row_slot, b.row_on, b.slot_on, acc, m, l,
        layer, n_tok, n_q, scale,
        q.stride(0), q.stride(1), b.far_k.stride(0), b.far_k.stride(2), b.far_k.stride(3),
        b.far_bias.stride(0), b.far_bias.stride(2), b.far_len.stride(0),
        b.q_cos.stride(0), b.q_cos.stride(2),
        acc.stride(0), acc.stride(1), acc.stride(2), m.stride(0), m.stride(1),
        SPLIT=SPLIT, KV=KV, G=groups, D=dim, HALF=half, BLOCK_Q=block_q, BLOCK_N=block_n,
        num_warps=8, num_stages=2,
    )  # fmt: skip
    _combine_kernel[(rows * KV,)](
        o_local, lse_local, b.row_slot, b.row_on, b.slot_on, acc, m, l,
        n_tok, n_q, n_parts, o_local.stride(0), o_local.stride(1),
        lse_local.stride(0), lse_local.stride(1),
        acc.stride(0), acc.stride(1), acc.stride(2), m.stride(0), m.stride(1),
        KV=KV, G=groups, D=dim, BLOCK_Q=block_q,
        num_warps=4,
    )  # fmt: skip
