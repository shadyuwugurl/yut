"""Backbone adapters of the V17 memory: what differs between the model families SGLang serves.

The memory core is the same for every backbone.  An adapter answers the questions whose answer
depends on how SGLang runs the family: which HF rotary embedding turns its keys, how a recurrent
state slot is laid out, how checkpoint keys name the language model, and which prompt tokens are
image or video placeholders.

Layouts.  The HF engram state is [heads, key_dim, value_dim].  SGLang's Gated DeltaNet slot is
[HV, Dv, Dk] (value by key); Mamba2 is [heads, head_dim, d_state] on both sides.
``state_from_engine`` / ``state_to_engine`` convert one slot (leading dimensions are kept).
"""

from __future__ import annotations

import importlib
import logging
import re
from typing import Optional

import torch
from torch import nn

# Relative: the manager's modules must import without the rest of SGLang (CPU tests).
from .host import ParameterSource, V17Directory

logger = logging.getLogger(__name__)

# Token kinds of the HF core (TEXT, IMAGE, VIDEO, AUDIO).
TEXT, IMAGE, VIDEO, AUDIO = 0, 1, 2, 3


def _given_kinds(ids: list[int], mm: Optional[dict]) -> Optional[list[int]]:
    """Token kinds the engine handed over with the request, if it did."""
    if not mm:
        return None
    kinds = mm.get("kinds")
    if kinds is None:
        kinds = mm.get("mm_token_type_ids")
    if kinds is None:
        return None
    return [int(kind) for kind in torch.as_tensor(kinds).reshape(-1).tolist()][
        : len(ids)
    ]


def _stack_experts(
    parameters: dict[str, ParameterSource],
    pattern: re.Pattern,
    stacks: dict[str, tuple[str, ...]],
) -> dict[str, ParameterSource]:
    """Checkpoints hold one tensor per MoE expert and projection; HF's parameter is their stack
    over the experts.  ``pattern`` splits a name into the experts' prefix, the expert number
    and the projection; ``stacks`` names each stacked parameter and the projections joined
    (along the first axis) inside one expert."""
    kept: dict[str, ParameterSource] = {}
    experts: dict[str, dict[int, dict[str, str]]] = {}
    for name, source in parameters.items():
        match = pattern.match(name)
        if match is None:
            kept[name] = source
            continue
        prefix, number, projection = match.group(1), int(match.group(2)), match.group(3)
        experts.setdefault(prefix, {}).setdefault(number, {})[projection] = (
            source.slices[0][0]
        )
    for prefix, numbered in experts.items():
        for target, projections in stacks.items():
            slices = tuple(
                tuple(numbered[number][projection] for projection in projections)
                for number in sorted(numbered)
            )
            kept[f"{prefix}.{target}"] = ParameterSource(slices=slices, stacked=True)
    return kept


class Backbone:
    """One backbone family as SGLang serves it: subclasses set the class attributes and override
    what differs."""

    # Module and class of HF's rotary embedding of the text model; None: no rotary.
    rotary_class: Optional[tuple[str, str]] = None
    # Checkpoint key prefixes of the language model, most specific first.
    language_prefixes: tuple[str, ...] = ("model.",)
    # Name endings of checkpoint tensors that are buffers in HF, not parameters.
    language_buffers: tuple[str, ...] = ()
    # Whether the local log-sum-exp must carry a learned sink logit (checked by the engine).
    has_sinks: bool = False

    def __init__(self, *, directory: V17Directory, engine, device):
        self.directory = directory
        self.config = directory.config
        self.text_config = directory.config.get_text_config()
        self.engine = engine
        self.device = torch.device(device)

    def rotary_embedding(self) -> Optional[nn.Module]:
        if self.rotary_class is None:
            return None
        module_name, class_name = self.rotary_class
        cls = getattr(importlib.import_module(module_name), class_name)
        # Its buffers are computed from the config; there are no weights to load.
        with torch.inference_mode(False):
            return cls(config=self.text_config).to(self.device)

    def language_parameter_name(self, key: str) -> Optional[str]:
        """A checkpoint key's name inside the language model, as HF's named_parameters has it."""
        for prefix in self.language_prefixes:
            if key.startswith(prefix):
                name = key[len(prefix) :]
                return None if name.endswith(self.language_buffers) else name
        return None

    def language_parameters(self, keys: list[str]) -> dict[str, ParameterSource]:
        """HF's language-model parameters and the checkpoint tensors each is made of.  It
        decides the fingerprint of the weights, and with it which store they open."""
        parameters = {}
        for key in keys:
            name = self.language_parameter_name(key)
            if name is not None:
                parameters[name] = ParameterSource(slices=((key,),))
        return parameters

    def token_kinds(self, ids: list[int], mm: Optional[dict]) -> list[int]:
        """TEXT, IMAGE or VIDEO for every prompt token."""
        given = _given_kinds(ids, mm)
        return [TEXT] * len(ids) if given is None else given

    def picture_placeholder(self) -> Optional[int]:
        """The token id that stands for a picture's tokens, if the model reads pictures."""
        return None

    def stored_tokens(self, ids: list[int], kinds: list[int]) -> list[int]:
        """Token ids as the store keeps them: the model's own placeholder id inside images and
        frames (SGLang pads those positions with per-image hash values)."""
        return list(ids)

    def state_from_engine(self, state: torch.Tensor) -> torch.Tensor:
        return state

    def state_to_engine(self, state: torch.Tensor) -> torch.Tensor:
        return state


class Qwen35Backbone(Backbone):
    """Qwen3.5 dense: full-attention layers carry the memory, Gated DeltaNet the engrams.

    q and k reach the attention backend after the fused norm + partial multimodal rotary; the
    last three quarters of the head are left alone, so votes need no un-rotation.
    """

    rotary_class = (
        "transformers.models.qwen3_5.modeling_qwen3_5",
        "Qwen3_5TextRotaryEmbedding",
    )
    language_prefixes = ("model.language_model.", "model.")

    def language_parameter_name(self, key: str) -> Optional[str]:
        # "model.visual.*" shares the text class's prefix but is not the language model.
        if key.startswith("model.visual."):
            return None
        return super().language_parameter_name(key)

    def token_kinds(self, ids: list[int], mm: Optional[dict]) -> list[int]:
        given = _given_kinds(ids, mm)
        if given is not None:
            return given
        if not mm:
            return [TEXT] * len(ids)
        image, video = self.config.image_token_id, self.config.video_token_id
        return [
            IMAGE if token == image else VIDEO if token == video else TEXT
            for token in ids
        ]

    def picture_placeholder(self) -> Optional[int]:
        return int(self.config.image_token_id)

    def stored_tokens(self, ids: list[int], kinds: list[int]) -> list[int]:
        if all(kind == TEXT for kind in kinds):
            return list(ids)
        placeholder = {
            IMAGE: self.config.image_token_id,
            VIDEO: self.config.video_token_id,
        }
        # audio has no placeholder here: its tokens are kept as given
        return [placeholder.get(kind, token) for token, kind in zip(ids, kinds)]

    def state_from_engine(self, state: torch.Tensor) -> torch.Tensor:
        return state.transpose(-1, -2)

    def state_to_engine(self, state: torch.Tensor) -> torch.Tensor:
        return state.transpose(-1, -2)


class Qwen35MoeBackbone(Qwen35Backbone):
    """Qwen3.5 MoE: the memory is the dense model's; only the experts' checkpoint layout
    differs (per expert gate, up and down projections; HF stacks gate|up and down)."""

    rotary_class = (
        "transformers.models.qwen3_5_moe.modeling_qwen3_5_moe",
        "Qwen3_5MoeTextRotaryEmbedding",
    )
    _EXPERT = re.compile(
        r"^(.*\.experts)\.(\d+)\.(gate_proj|up_proj|down_proj)\.weight$"
    )
    _STACKS = {"gate_up_proj": ("gate_proj", "up_proj"), "down_proj": ("down_proj",)}

    def language_parameters(self, keys: list[str]) -> dict[str, ParameterSource]:
        return _stack_experts(
            super().language_parameters(keys), self._EXPERT, self._STACKS
        )


class Qwen4ExpBackbone(Qwen35MoeBackbone):
    """Qwen4-Exp: indexed-attention layers carry the memory, Gated DeltaNet the engrams.

    The live context is read through SGLang's sparse backend (QSA picks the blocks); what the
    memory recalls is read whole, as in HF.  The sparse backend must hand over the log-sum-exp
    of the keys it read.
    """

    rotary_class = (
        "transformers.models.qwen4_exp.modeling_qwen4_exp",
        "Qwen4ExpTextRotaryEmbedding",
    )
    language_buffers = (
        "ple_embedding.layer_multipliers",
        "ple_embedding.ngram_heads_offsets",
        "ple_embedding.ngram_heads_vocab_sizes",
    )
    _SHARD = re.compile(r"^(.*\.ngram_embedding)\.shard_(\d+)\.weight$")

    def language_parameters(self, keys: list[str]) -> dict[str, ParameterSource]:
        """The n-gram embedding is saved in shards; HF's parameter is their concatenation."""
        kept: dict[str, ParameterSource] = {}
        shards: dict[str, dict[int, str]] = {}
        for name, source in super().language_parameters(keys).items():
            match = self._SHARD.match(name)
            if match is None:
                kept[name] = source
            else:
                shards.setdefault(match.group(1), {})[int(match.group(2))] = (
                    source.slices[0][0]
                )
        for prefix, numbered in shards.items():
            joined = tuple(numbered[number] for number in sorted(numbered))
            kept[f"{prefix}.weight"] = ParameterSource(slices=(joined,))
        return kept


class NemotronHBackbone(Backbone):
    """Nemotron-H: attention blocks without positions carry the memory, Mamba2 the engrams.

    Nothing is rotated and stored keys are compared with queries on every dimension.  A Mamba2
    state decays by one scalar per head, so composing engrams is exact.  Only images are read
    by the memory; video and audio prompts run without it (the engine registers no request).
    """

    # Checkpoints keep the legacy name "backbone" for what HF calls "model".
    language_prefixes = (
        "language_model.backbone.",
        "language_model.model.",
        "backbone.",
        "model.",
    )
    language_buffers = ("e_score_correction_bias",)
    _EXPERT = re.compile(r"^(.*\.mixer\.experts)\.(\d+)\.(up_proj|down_proj)\.weight$")
    _STACKS = {"up_proj": ("up_proj",), "down_proj": ("down_proj",)}

    def language_parameters(self, keys: list[str]) -> dict[str, ParameterSource]:
        return _stack_experts(
            super().language_parameters(keys), self._EXPERT, self._STACKS
        )

    def token_kinds(self, ids: list[int], mm: Optional[dict]) -> list[int]:
        given = _given_kinds(ids, mm)
        if given is not None:
            return given
        if not mm:
            return [TEXT] * len(ids)
        image = self.config.image_token_id
        return [IMAGE if token == image else TEXT for token in ids]

    def picture_placeholder(self) -> Optional[int]:
        return int(self.config.image_token_id)

    def stored_tokens(self, ids: list[int], kinds: list[int]) -> list[int]:
        if all(kind == TEXT for kind in kinds):
            return list(ids)
        image = self.config.image_token_id
        # SGLang reads Nemotron's videos at <video> tokens and audio at <so_embedding> ones
        return [image if kind == IMAGE else token for token, kind in zip(ids, kinds)]


class GptOssBackbone(Backbone):
    """GPT-OSS: the full-attention layers carry the memory; there is no recurrent pathway.

    The rotary embedding turns every dimension, so the manager un-rotates the queries it votes
    with.  YaRN's constant stays in the queries and keys as SGLang rotates them, which is where
    HF's memory folds it.  The learned sink must be part of the local log-sum-exp.
    """

    rotary_class = (
        "transformers.models.gpt_oss.modeling_gpt_oss",
        "GptOssRotaryEmbedding",
    )
    has_sinks = True


_BACKBONES: dict[str, type[Backbone]] = {
    "qwen_dense_v17": Qwen35Backbone,
    "qwen_moe_v17": Qwen35MoeBackbone,
    "qwen4_exp_v17": Qwen4ExpBackbone,
    "nemotron_h_v17": NemotronHBackbone,
    "gpt_oss_v17": GptOssBackbone,
}


def build_backbone(*, directory: V17Directory, engine, device) -> Backbone:
    backbone = _BACKBONES.get(directory.package)
    if backbone is None:
        raise ValueError(
            f"the V17 package {directory.package} has no SGLang backbone adapter "
            f"(served: {sorted(_BACKBONES)})"
        )
    return backbone(directory=directory, engine=engine, device=device)
