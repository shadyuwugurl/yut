"""Experimental inference-only caching of exact FP32 norm-weight promotions.

Publisher RMSNorm already converts its weight to float32 on every forward.
Retain that exact promoted value while selected, leaving its forward arithmetic
unchanged. Original parameters are retained and restored for comparison arms.
Do not use this selector with an optimizer or mutable/training weights.
"""
import torch


def select_cached_norm_weights(model, enabled):
    pairs = getattr(model, '_spark_norm_weight_pairs', None)
    if pairs is None:
        pairs = []
        for module in model.modules():
            if type(module).__name__ == 'Spark2_5RMSNorm':
                original = module.weight
                promoted = torch.nn.Parameter(original.detach().float(), requires_grad=original.requires_grad)
                pairs.append((module, original, promoted, original._version))
        if not pairs:
            raise ValueError('No publisher RMSNorm modules found')
        model._spark_norm_weight_pairs = pairs
    for module, original, promoted, version in pairs:
        if original._version != version:
            raise ValueError('Original norm weights changed after inference cache creation')
        module.weight = promoted if enabled else original
    return len(pairs)
