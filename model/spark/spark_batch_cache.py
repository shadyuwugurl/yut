"""Experimental cache allocation helper; not installed in the live writer.

The pinned Transformers sliding cache retains a view into all prefill tokens.
Copy only its already-selected window after a long update, allowing that larger
allocation to be freed when attention finishes. Returned attention tensors,
retained values, sequence lengths and mask offsets remain those of the original.
This does not provide batching, change the window, or bound request lengths.
"""
from transformers.cache_utils import DynamicCache, DynamicSlidingWindowLayer


class CompactPrefillSlidingLayer(DynamicSlidingWindowLayer):
    def update(self, key_states, value_states, cache_kwargs=None):
        full_keys, full_values = super().update(key_states, value_states, cache_kwargs)
        if full_keys.shape[-2] > self.sliding_window:
            # Attention still needs the complete returned tensors for this call.
            # Later calls need only the exact window the upstream class retained.
            self.keys = self.keys.clone()
            self.values = self.values.clone()
        return full_keys, full_values


def make_compact_prefill_cache(config):
    cache = DynamicCache(config=config)
    for index, layer in enumerate(cache.layers):
        if isinstance(layer, DynamicSlidingWindowLayer):
            if type(layer) is not DynamicSlidingWindowLayer or layer.is_initialized:
                raise ValueError('Expected a fresh pinned DynamicSlidingWindowLayer')
            cache.layers[index] = CompactPrefillSlidingLayer(layer.sliding_window)
    return cache
