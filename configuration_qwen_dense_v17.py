"""Configuration of Qwen3.5 dense + episodic memory with reinstatement (V17): the memory options
and their validation, and the config classes (text and vision-language).

Every option is a structural choice fixed before use; none is fitted to data, and the memory adds
no parameters to the backbone's. Kept in the model directory next to config.json, as
trust_remote_code requires.
"""
import copy
import math
from typing import Mapping

from huggingface_hub.dataclasses import strict
from transformers import Qwen3_5Config, Qwen3_5TextConfig


# ==========================================================================
# V17 memory options. This section is the same, character for character, in
# every V17 model directory.
# ==========================================================================

DEFAULTS = {
    # identity of the store; None names it after the weights' fingerprint (the same weights
    # find the same store, other weights another one)
    'namespace': None,
    # 'auto': every inference forward reads and writes a durable store on disk;
    # 'ephemeral': the same store in a temporary directory removed with the model object
    'lifecycle': 'auto',
    'storage_path': None,
    # 'all' writes every processed prompt token; 'none' only reads
    'write_policy': 'all',
    # live context of the current episode: its first tokens (attention sinks, system
    # prompt; InfLLM keeps 128) and its most recent tokens; older tokens are recalled
    'sink_tokens': 128, 'local_window': 32768,
    # prompts are encoded in chunks (InfLLM: 512); an event holds at most this many
    # text tokens (InfLLM memory units of 128); images and video frames are whole events
    'chunk_size': 512, 'max_event_tokens': 128,
    # recall, decided once per row for every memory layer and both pathways. A stored event is
    # dismissed when the bound on the attention it could receive, relative to the attention
    # mass of the local context, is negligible at every layer and KV head: all dismissed
    # events together could take at most recall_tolerance there (0 dismisses none). The rest
    # are ranked by the attention their stored keys would actually take from the queries just
    # computed (their vote); an event is recalled when its vote reaches recall_ratio of the
    # best vote (0 recalls every event that was not dismissed) and, averaged over memory
    # layers and KV heads, recall_floor: a question that no memory answers recalls nothing.
    # memory_tokens caps the recalled tokens (InfLLM: 32 x 128)
    'recall_tolerance': 1e-3, 'recall_ratio': 0.5, 'recall_floor': 0.018, 'memory_tokens': 4096,
    # while a row generates, the vote is taken again from what the generated tokens ask (the
    # events found then are attended, their engrams composed behind what the row has read), and
    # a prompt read again with its recall in place is voted on again. False keeps what the first
    # reading of the prompt's tokens recalled: queries formed with recalled events in place, and
    # those of generated tokens, have no calibration of their own, and a backbone whose attention
    # carries no positions recalls with them whatever looks like the prompt or tells a reply what
    # to do (measured on Nemotron 3.5 Super VL)
    'recall_while_decoding': True,
    # reinstatement of the recurrent pathway: on backbones with recurrent layers every event
    # is stored with the state it leaves in them (rank state_rank per layer and head) and
    # recalled events are composed into the state the live context reads from. False leaves
    # the recurrent layers with the live episode only, as V13 did
    'reinstate': True, 'state_rank': 2,
    # Payloads retain their write-time representation throughout their lifetime.
    'recent_format': 'fp8', 'archive_format': 'fp8', 'archive_after_seconds': 7 * 86400,
    # Sleep organizes observations and records associations.
    'sleep': True,
    # an event bridged to one the vote recalled is recalled at this share of the best vote
    # instead of recall_ratio (one hop)
    'linked_ratio': 0.35,
    # One unambiguous sleep-confirmed companion of a directly voted event may fill spare far KV.
    'recall_bridge_context': False,
    # Identity factor retained for readers of the shared configuration.
    'downscale': 1.0,
}

IDENTITY_OPTIONS = ('namespace',)
FORMATS = ('bf16', 'fp8', 'tq4')


def memory_options(config: Mapping | None = None) -> dict:
    options = dict(DEFAULTS)
    options.update(config or {})
    if 'archive_format' not in (config or {}):
        options['archive_format'] = options['recent_format']
    unknown = set(options) - set(DEFAULTS)
    if unknown:
        raise ValueError(f'unknown memory options: {sorted(unknown)}')
    if options['namespace'] is not None and (not isinstance(options['namespace'], str) or not options['namespace']):
        raise ValueError('namespace must be None or identify a model/tokenizer/weights revision')
    for key in ('local_window', 'chunk_size', 'max_event_tokens', 'memory_tokens'):
        if type(options[key]) is not int or options[key] < 1:
            raise ValueError(f'{key} must be a positive integer')
    if type(options['sink_tokens']) is not int or options['sink_tokens'] < 0:
        raise ValueError('sink_tokens must be a nonnegative integer')
    if options['local_window'] < options['max_event_tokens'] + options['chunk_size']:
        # text tokens leave the window only after their event is closed and stored
        raise ValueError('local_window must hold at least max_event_tokens + chunk_size tokens')
    tolerance = options['recall_tolerance']
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or not 0 <= tolerance < 1:
        raise ValueError('recall_tolerance must lie in [0, 1)')
    for key in ('recall_ratio', 'recall_floor', 'linked_ratio'):
        if type(options[key]) not in (int, float) or not math.isfinite(options[key]) or not 0 <= options[key] <= 1:
            raise ValueError(f'{key} must lie in [0, 1]')
    downscale = options['downscale']
    if type(downscale) not in (int, float) or downscale != 1:
        raise ValueError('V17 preserves association strength across idle periods (downscale=1)')
    if type(options['state_rank']) is not int or options['state_rank'] < 1:
        raise ValueError('state_rank must be a positive integer')
    if options['lifecycle'] not in ('auto', 'ephemeral'):
        raise ValueError('lifecycle must be auto or ephemeral')
    if options['write_policy'] not in ('all', 'none'):
        raise ValueError('write_policy must be all or none')
    for key in ('recent_format', 'archive_format'):
        if options[key] not in FORMATS:
            raise ValueError(f'{key} must be one of {FORMATS}')
    if options['archive_format'] != options['recent_format']:
        raise ValueError('V17 preserves the capture format in the archive (archive_format must equal recent_format)')
    if type(options['archive_after_seconds']) not in (int, float) or not options['archive_after_seconds'] >= 0:
        raise ValueError('archive_after_seconds must be a nonnegative number')
    if options['storage_path'] is not None and not isinstance(options['storage_path'], str):
        raise ValueError('storage_path must be a string or None')
    for key in ('sleep', 'reinstate', 'recall_while_decoding', 'recall_bridge_context'):
        if type(options[key]) is not bool:
            raise ValueError(f'{key} must be a bool')
    return options


def identity_options(options: Mapping) -> dict:
    return {key: options[key] for key in IDENTITY_OPTIONS}


# ==========================================================================
# End of the V17 memory options.
# ==========================================================================

# --------------------------------------------------------------------------
# Configure a Qwen3.5 dense backbone (text or vision-language) with the memory.
#
# Only the full-attention layers carry memory: their keys and values are what a
# pretrained model already knows how to read. The Gated DeltaNet layers keep their
# own recurrent state of the live episode, and the vision tower runs unchanged.
# --------------------------------------------------------------------------

CONFIG_ATTRIBUTE = 'qwen_dense_v17_memory_config'


def v17_memory_config(config, *, namespace=None, overrides=None) -> dict:
    """Fully explicit memory configuration for a Qwen3.5 dense text or multimodal config."""
    if 'full_attention' not in list(config.get_text_config().layer_types):
        raise ValueError('the episodic memory needs at least one full-attention layer')
    memory = dict(namespace=namespace)
    if overrides:
        memory.update(copy.deepcopy(overrides))
    return memory_options(memory)


def configure_qwen_dense_v17(config, *, namespace=None, overrides=None):
    """Attach the memory configuration without altering any Qwen setting."""
    setattr(config, CONFIG_ATTRIBUTE, v17_memory_config(config, namespace=namespace, overrides=overrides))
    return config


# --------------------------------------------------------------------------
# Config classes. model_type stays the backbone's own ("qwen3_5_text", "qwen3_5"),
# so Transformers' checkpoint conversions keep applying when an official Qwen3.5
# checkpoint is loaded; the architecture is identified by auto_map and
# trust_remote_code.
# --------------------------------------------------------------------------


@strict
class QwenDenseV17TextConfig(Qwen3_5TextConfig):
    r"""
    Qwen3.5 dense text configuration with the episodic KV memory of V17 (reinstatement and sleep).

    qwen_dense_v17_memory_config (`dict`, *optional*):
        The memory options, validated by `memory_options` (see `DEFAULTS`). `configure_qwen_dense_v17`
        fills them in explicitly; without a namespace the store is named after the weights.
    """

    qwen_dense_v17_memory_config: dict | None = None


@strict
class QwenDenseV17Config(Qwen3_5Config):
    r"""
    Qwen3.5 dense vision-language configuration with the episodic KV memory of V17 (reinstatement and sleep).

    qwen_dense_v17_memory_config (`dict`, *optional*):
        The memory options, validated by `memory_options` (see `DEFAULTS`). `configure_qwen_dense_v17`
        fills them in explicitly; without a namespace the store is named after the weights.
    """

    qwen_dense_v17_memory_config: dict | None = None


QwenDenseV17TextConfig.register_for_auto_class()
QwenDenseV17Config.register_for_auto_class()
