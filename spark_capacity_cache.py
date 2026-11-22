"""Experimental inference cache: block growth for full-attention layers only.

Append into capacity buffers instead of concatenating the whole history at each
decode step. Capacity is allocation granularity, not a token/context limit.
Sliding layers retain the existing compact-prefill implementation. Returned
views are for the current forward, as with an in-place inference cache.
"""
import torch
from transformers.cache_utils import DynamicLayer
from spark_batch_cache import make_compact_prefill_cache


class CapacityDynamicLayer(DynamicLayer):
    def __init__(self, block_size=512):
        super().__init__()
        if type(block_size) is not int or block_size <= 0:
            raise ValueError('Allocation block size must be positive')
        self.block_size = block_size
        self._key_buffer = self._value_buffer = None

    def _clear_buffers(self):
        self._key_buffer = self._value_buffer = None

    def _append(self, buffer, current, incoming, length):
        needed = length + incoming.shape[-2]
        reusable = (buffer is not None and buffer.dtype == incoming.dtype
                    and buffer.device == incoming.device
                    and buffer.shape[:2] == incoming.shape[:2]
                    and buffer.shape[-1] == incoming.shape[-1]
                    and buffer.shape[-2] >= needed
                    and current.untyped_storage().data_ptr() == buffer.untyped_storage().data_ptr()
                    and current.storage_offset() == 0)
        if not reusable:
            capacity = max(self.block_size, ((needed+self.block_size-1)//self.block_size)*self.block_size)
            buffer = incoming.new_empty((*incoming.shape[:-2], capacity, incoming.shape[-1]))
            if length:
                buffer[..., :length, :].copy_(current)
        buffer[..., length:needed, :].copy_(incoming)
        return buffer, buffer[..., :needed, :]

    def update(self, key_states, value_states, cache_kwargs=None):
        # Preserve the original differentiable path outside inference/no_grad.
        if torch.is_grad_enabled():
            self._clear_buffers()
            return super().update(key_states, value_states, cache_kwargs)
        if not self.is_initialized:
            self.lazy_initialization(key_states)
        length = self.get_seq_length()
        self._key_buffer, self.keys = self._append(self._key_buffer, self.keys, key_states, length)
        self._value_buffer, self.values = self._append(self._value_buffer, self.values, value_states, length)
        return self.keys, self.values

    def reorder_cache(self, beam_idx):
        super().reorder_cache(beam_idx)
        self._clear_buffers()

    def batch_repeat_interleave(self, repeats):
        super().batch_repeat_interleave(repeats)
        self._clear_buffers()

    def batch_select_indices(self, indices):
        super().batch_select_indices(indices)
        self._clear_buffers()

    def offload(self):
        super().offload()
        # Release the GPU backing buffers after moving the active views.
        self._clear_buffers()


def make_capacity_cache(config, block_size=512):
    cache = make_compact_prefill_cache(config)
    for index, layer in enumerate(cache.layers):
        if type(layer) is DynamicLayer:
            assert not layer.is_initialized
            cache.layers[index] = CapacityDynamicLayer(block_size)
    return cache
