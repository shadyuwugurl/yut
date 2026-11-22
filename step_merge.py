"""The DECODE / TARGET_VERIFY merge over the manager's static buffers (captured into CUDA graphs).

A step's rows are bound to slots before the replay (`row_slot`, `row_on`); each slot holds its far
context (`parts._StepBuffers`).  On CUDA the merge is the two Triton kernels of `merge_kernels`,
checked against the torch path below on random data at this model's shapes before any graph is
captured; the torch path serves otherwise.
"""

from __future__ import annotations

import logging

import msgspec
import torch

from . import merge_kernels
from .merge_kernels import splits_of, triton

logger = logging.getLogger(__name__)

# Largest output difference of the kernels against the torch path, relative to the output's
# scale, that the self-check accepts (bf16 rounding of the result alone reaches 4e-3).
TOLERANCE = 1e-2
# Rows of the self-check's step: one without a slot, one whose slot is off, two that read.
CHECK_ROWS = 4


class _Part(msgspec.Struct):
    """A far context's fields the prefill kernel reads (self-check)."""

    turned: torch.Tensor
    values: torch.Tensor
    valid: torch.Tensor


class StepMerge:
    def __init__(
        self,
        *,
        buffers,
        kv_heads: int,
        groups: int,
        head_dim: int,
        half: int,
        far_cap: int,
        tokens: int,
        rows: int,
        scale: float,
        dtype,
        device,
        merge_attention,
        attend_with_lse=None,
    ):
        self.buffers = buffers
        self.attend_with_lse = attend_with_lse
        self.kv_heads, self.groups, self.head_dim, self.half = kv_heads, groups, head_dim, half
        self.heads = kv_heads * groups
        self.far_cap = far_cap
        self.tokens, self.rows, self.scale = tokens, rows, scale
        self.dtype, self.device = dtype, torch.device(device)
        self.merge_attention = merge_attention
        self.bmm_out_dtype = self._probe_bmm_out_dtype()
        self.fused = False  # the decode-step kernels
        self.part_kernel = False  # the prefill part kernel
        self._scratch = None

    # ----- the merge -----

    def merge(self, index: int, q, o_local, lse_local, rows: int):
        """Record the step's queries and local log-sum-exp for the next eager step, then merge
        what each row's slot holds into its local attention: q, o_local [rows * n, heads, d],
        lse_local [rows * n, heads] -> the merged output (o_local itself on the fused path)."""
        b, n = self.buffers, q.shape[0] // rows
        b.rec_q[index, :rows, :n].copy_(q.reshape(rows, n, self.heads, self.head_dim))
        b.rec_lse[index, :rows, :n].copy_(lse_local.reshape(rows, n, self.heads))
        if self.fused and self._fits(q, o_local, lse_local):
            acc, m, l = self._scratch
            merge_kernels.step_merge(
                q=q,
                o_local=o_local,
                lse_local=lse_local,
                buffers=b,
                layer=index,
                rows=rows,
                groups=self.groups,
                half=self.half,
                far_cap=self.far_cap,
                scale=self.scale,
                acc=acc,
                m=m,
                l=l,
            )
            return o_local
        return self.torch_merge(index, q, o_local, lse_local, rows)

    def _fits(self, q, o_local, lse_local) -> bool:
        """The kernels read the backend's tensors as they are: the model dtype, float32 log-sum-
        exp, unit stride in the last dim."""
        return (
            q.dtype == self.dtype
            and o_local.dtype == self.dtype
            and lse_local.dtype == torch.float32
            and q.stride(-1) == 1
            and o_local.stride(-1) == 1
        )

    def torch_merge(self, index: int, q, o_local, lse_local, rows: int):
        """The same merge in torch ops: one softmax over the far context, merged into the local
        attention; rows whose slot is off keep it exactly."""
        b, KV, G, d = self.buffers, self.kv_heads, self.groups, self.head_dim
        total = q.shape[0]
        n = total // rows
        slots = b.row_slot[:rows]
        BK, Q, L = rows * KV, G * n, self.far_cap
        grouped = (
            q.reshape(rows, n, KV, G, d).permute(0, 2, 3, 1, 4).reshape(rows, KV, Q, d)
        )
        queries = self._turn_queries(index, grouped.float(), slots).reshape(BK, Q, d)
        mem_out, mem_lse = self.dense_attention(
            queries,
            b.far_k[index].index_select(0, slots).reshape(BK, L, d),
            b.far_v[index].index_select(0, slots).reshape(BK, L, d),
            b.far_bias[index].index_select(0, slots).reshape(BK, L),
        )
        local = (
            o_local.reshape(rows, n, KV, G, d).permute(0, 2, 3, 1, 4).reshape(BK, Q, d)
        )
        local = local.float()
        lse = (
            lse_local.reshape(rows, n, KV, G).permute(0, 2, 3, 1).reshape(BK, Q).float()
        )
        merged = self.merge_attention(local, lse, mem_out, mem_lse)
        on = b.slot_on.index_select(0, slots) * b.row_on[:rows]
        active = (on > 0).repeat_interleave(KV).view(BK, 1, 1)
        merged = torch.where(active, merged, local)
        merged = merged.reshape(rows, KV, G, n, d).permute(0, 3, 1, 2, 4)
        return merged.reshape(total, self.heads, d).to(o_local.dtype)

    def _turn_queries(self, index: int, grouped, slots):
        """Turn each row's queries [rows, KV, Q, d] by its slot's shift."""
        half = self.half
        if half == 0:
            return grouped
        b = self.buffers
        cos = b.q_cos[index].index_select(0, slots).unsqueeze(2)
        sin = b.q_sin[index].index_select(0, slots).unsqueeze(2)
        first, second = grouped[..., :half], grouped[..., half : 2 * half]
        return torch.cat(
            (
                first * cos - second * sin,
                second * cos + first * sin,
                grouped[..., 2 * half :],
            ),
            dim=-1,
        )

    def dense_attention(self, queries, keys, values, bias):
        """softmax(q k^T * scale + bias) v over every key of the buffers [BK, L, d], and its
        log-sum-exp (0 and -inf where no key is valid)."""
        scores = self._bmm32(
            queries, keys.transpose(1, 2)
        ) * self.scale + bias.unsqueeze(1)
        lse = torch.logsumexp(scores, dim=-1)
        base = torch.where(torch.isfinite(lse), lse, torch.zeros_like(lse))
        weights = torch.exp(scores - base.unsqueeze(-1))
        return self._bmm32(weights, values), lse

    def _bmm32(self, a, b):
        """a @ b in float32 from operands in the buffers' dtype, without widening b first."""
        if b.dtype == torch.float32:
            return torch.bmm(a.float(), b)
        if self.bmm_out_dtype:
            return torch.bmm(a.to(b.dtype), b, out_dtype=torch.float32)
        return torch.bmm(a.float(), b.float())

    def _probe_bmm_out_dtype(self) -> bool:
        if self.dtype == torch.float32:
            return False
        try:
            probe = torch.zeros(1, 1, 8, dtype=self.dtype, device=self.device)
            torch.bmm(probe, probe.transpose(1, 2), out_dtype=torch.float32)
        except (TypeError, RuntimeError):
            return False
        return True

    # ----- the kernels and their check -----

    def enable_kernels(self) -> bool:
        """Use the kernels when they agree with the torch path at this model's shapes, for every
        token count a step can have (Triton compiles them now, before graphs are captured)."""
        if triton is None or self.device.type != "cuda":
            return False
        splits = splits_of(self.far_cap)
        # rows enough for a step and for the self-check's own
        rows = max(self.rows, CHECK_ROWS)
        shape = (rows * self.kv_heads, splits, self.groups * self.tokens)
        self._scratch = (
            torch.empty(*shape, self.head_dim, dtype=torch.float32, device=self.device),
            torch.empty(*shape, dtype=torch.float32, device=self.device),
            torch.empty(*shape, dtype=torch.float32, device=self.device),
        )
        try:
            worst = self.kernel_error()
            torch.cuda.synchronize(self.device)
            if worst > TOLERANCE:
                raise ValueError(f"output differs by {worst:.1e}")
        except Exception as error:  # the torch path serves
            logger.warning(
                "V17 memory: the step-merge kernels are unavailable (%s); decoding steps "
                "merge with torch ops",
                error,
            )
            self._scratch = None
            return False
        self.fused = True
        if self.attend_with_lse is not None:
            try:
                worst = self.part_error()
                torch.cuda.synchronize(self.device)
                if worst > TOLERANCE:
                    raise ValueError(f"output differs by {worst:.1e}")
                self.part_kernel = True
            except Exception as error:  # the torch path serves
                logger.warning(
                    "V17 memory: the prefill merge kernel is unavailable (%s); prefills "
                    "merge with torch ops",
                    error,
                )
        return True

    def merge_part(self, queries, out, lse, part):
        """A prefill part (a far context, keys turned) merged into out and lse [KV, Q, d] /
        [KV, Q] float32; returns the new pair."""
        if self.part_kernel:
            return merge_kernels.merge_part(
                queries=queries,
                out=out,
                lse=lse,
                keys=part.turned,
                values=part.values,
                valid=part.valid,
                scale=self.scale,
            )
        part_out, part_lse = self.attend_with_lse(
            queries, part.turned, part.values, self.scale, key_valid=part.valid
        )
        return self.merge_attention(out, lse, part_out, part_lse), torch.logaddexp(
            lse, part_lse
        )

    def part_error(self) -> float:
        """The prefill kernel against the torch path: two parts chained, of a few lengths, with
        invalid keys, for more queries than one program holds."""
        generator = torch.Generator().manual_seed(1)
        KV, d = self.kv_heads, self.head_dim

        def randn(*shape):
            return torch.randn(*shape, generator=generator).to(self.device)

        worst = 0.0
        for count, lengths in ((3, (77, 8)), (130, (300, 1)), (512, (self.far_cap, 8))):
            n_q = self.groups * count
            queries = 0.3 * randn(KV, n_q, d)
            out, lse = randn(KV, n_q, d), randn(KV, n_q)
            expected = (out, lse)
            found = (out, lse)
            for length in lengths:
                part = _Part(
                    turned=randn(KV, length, d).to(self.dtype),
                    values=randn(KV, length, d).to(self.dtype),
                    valid=randn(KV, length) > -0.5,
                )
                part_out, part_lse = self.attend_with_lse(
                    queries, part.turned, part.values, self.scale, key_valid=part.valid
                )
                expected = (
                    self.merge_attention(expected[0], expected[1], part_out, part_lse),
                    torch.logaddexp(expected[1], part_lse),
                )
                found = merge_kernels.merge_part(
                    queries=queries, out=found[0], lse=found[1], keys=part.turned,
                    values=part.values, valid=part.valid, scale=self.scale,
                )  # fmt: skip
            scale = expected[0].abs().max().clamp_min(1e-6)
            worst = max(worst, float((found[0] - expected[0]).abs().max() / scale))
            finite = torch.isfinite(expected[1])
            if not torch.equal(finite, torch.isfinite(found[1])):
                raise ValueError("log-sum-exp differs")
            # natural-log units: 0.05 is a 5% weight against the next part's
            if float((found[1] - expected[1])[finite].abs().max()) > 5e-2:
                raise ValueError("log-sum-exp differs")
        return worst

    def kernel_error(self) -> float:
        """The kernels against the torch path on random data in a scratch copy of the buffers:
        far contexts of several lengths (one empty) with invalid keys among the valid ones,
        turned queries, a row without a slot and a slot that is off.  Raises when a row that
        reads nothing changes."""
        from .parts import _StepBuffers

        generator = torch.Generator().manual_seed(0)
        KV, d, half = self.kv_heads, self.head_dim, self.half
        far_cap = min(self.far_cap, 3 * merge_kernels.SPLIT + 64)
        slots, rows = 3, CHECK_ROWS
        scratch = _StepBuffers(
            layers=2, slots=slots, rows=rows, kv_heads=KV, heads=self.heads, head_dim=d,
            half=half, far_len=far_cap, tokens=self.tokens, window=1,
            dtype=self.dtype, device=self.device,
        )  # fmt: skip

        def randn(*shape):
            return torch.randn(*shape, generator=generator)

        lengths = torch.tensor([[far_cap, 77], [5, 0], [far_cap // 3, 1]])  # [slot, kv]
        for layer in range(2):
            scratch.far_k[layer].copy_(randn(slots, KV, far_cap, d))
            scratch.far_v[layer].copy_(randn(slots, KV, far_cap, d))
            for slot in range(slots):
                for kv in range(KV):
                    length = int(lengths[slot, kv % 2])
                    scratch.far_len[layer, slot, kv] = length
                    # a head with fewer keys than the longest is padded with invalid ones
                    valid = (randn(length) > -1.0).to(self.device)
                    scratch.far_bias[layer, slot, kv, :length].masked_fill_(valid, 0.0)
            if half:
                angle = randn(slots, KV, half).to(self.device)
                scratch.q_cos[layer].copy_(torch.cos(angle))
                scratch.q_sin[layer].copy_(torch.sin(angle))
        scratch.slot_on.copy_(torch.tensor([1.0, 1.0, 0.0]))  # slot 2 holds nothing
        scratch.row_slot.copy_(torch.tensor([2, 0, 0, 1]))
        scratch.row_on.copy_(torch.tensor([1.0, 0.0, 1.0, 1.0]))  # row 1 has no slot
        reads = torch.tensor([False, False, True, True])
        held = self.buffers, self.far_cap
        self.buffers, self.far_cap = scratch, far_cap
        acc, m, l = self._scratch
        worst = 0.0
        try:
            for n in range(1, self.tokens + 1):
                total = rows * n
                q = (0.3 * randn(total, self.heads, d)).to(self.device, self.dtype)
                o = randn(total, self.heads, d).to(self.device, self.dtype)
                lse = randn(total, self.heads).to(self.device)
                expected = self.torch_merge(1, q, o, lse, rows)
                found = o.clone()
                merge_kernels.step_merge(
                    q=q, o_local=found, lse_local=lse, buffers=scratch, layer=1, rows=rows,
                    groups=self.groups, half=half, far_cap=far_cap,
                    scale=self.scale, acc=acc, m=m, l=l,
                )  # fmt: skip
                by_row = (found.view(rows, n, -1), expected.view(rows, n, -1), o.view(rows, n, -1))
                for row in range(rows):
                    if not reads[row] and not torch.equal(by_row[0][row], by_row[2][row]):
                        raise ValueError(f"row {row}, which reads nothing, changed")
                scale = expected.float().abs().max().clamp_min(1e-6)
                worst = max(worst, float((found.float() - expected.float()).abs().max() / scale))
        finally:
            self.buffers, self.far_cap = held
        return worst
