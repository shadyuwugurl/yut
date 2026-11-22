"""The HF V17 code of a model directory, and the model object its ``MemoryRuntime`` runs on here.

A V17 directory ships its memory as remote code next to config.json.  ``load_directory`` imports
that module the way transformers does under ``trust_remote_code``; nothing of it is copied into
SGLang.  The module's ``MemoryRuntime`` expects the HF model.  Inside SGLang it gets a ``Host``:
the memory options, the layer layout, HF's rotary embedding (no weights), a clock and the
fingerprint of the checkpoint.  The backbone's weights are never built, so a quantised checkpoint
of any size is served.  Backbone functions the runtime calls (``memory_rotate``,
``memory_rotary_layout``, ``memory_recurrent_layout``) are the HF architecture class's own, run on
the host.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sys
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import msgspec
import torch
from torch import nn

logger = logging.getLogger(__name__)

# HF's memory_key_space samples this many values of every parameter.
KEY_SPACE_SAMPLES = 64
# Tensors up to this many elements are read whole for the fingerprint; larger ones row by row.
WHOLE_READ_ELEMENTS = 1 << 22


class V17Directory(msgspec.Struct, frozen=True):
    path: str
    module: Any  # the directory's modeling module (remote code)
    architecture: Any  # the V17 class config.json names
    config: Any  # HF config object, of the directory's own config class
    options: dict  # validated memory options (the 22 of the module's DEFAULTS)

    @property
    def package(self) -> str:
        return self.module.PACKAGE


def _model_class_reference(config: dict) -> str:
    architecture = config["architectures"][0]
    for key, reference in config.get("auto_map", {}).items():
        if key != "AutoConfig" and reference.rsplit(".", 1)[-1] == architecture:
            return reference
    raise ValueError(
        f"config.json names the architecture {architecture} but its auto_map has no "
        "remote-code class for it: not a V17 model directory"
    )


def load_directory(model_path: str) -> V17Directory:
    from transformers import AutoConfig
    from transformers.dynamic_module_utils import get_class_from_dynamic_module

    raw = json.loads((Path(model_path) / "config.json").read_text())
    architecture = get_class_from_dynamic_module(
        _model_class_reference(raw), str(model_path)
    )
    module = sys.modules[architecture.__module__]
    # The directory's own config class, as its auto_map names it: an engine may have registered
    # its own class for the backbone's model_type with AutoConfig (vLLM does, for Qwen4-Exp), and
    # AutoConfig then returns that one, without the memory's layer kinds.
    reference = (raw.get("auto_map") or {}).get("AutoConfig")
    if reference is None:
        config = AutoConfig.from_pretrained(str(model_path), trust_remote_code=True)
    else:
        config_class = get_class_from_dynamic_module(reference, str(model_path))
        config = config_class.from_pretrained(str(model_path))
    options = module.memory_options(getattr(config, module.CONFIG_ATTRIBUTE))
    return V17Directory(
        path=str(model_path),
        module=module,
        architecture=architecture,
        config=config,
        options=options,
    )


# ===== Checkpoint files =====


def weight_files(model_path: str) -> dict[str, str]:
    """Checkpoint key -> safetensors file holding it."""
    directory = Path(model_path)
    index = directory / "model.safetensors.index.json"
    if index.exists():
        weight_map = json.loads(index.read_text())["weight_map"]
        return {key: str(directory / name) for key, name in weight_map.items()}
    from safetensors import safe_open

    files = {}
    for path in sorted(directory.glob("*.safetensors")):
        with safe_open(str(path), "pt") as handle:
            for key in handle.keys():
                files[key] = str(path)
    return files


def _read_elements(piece, shape: tuple[int, ...], offsets: list[int]) -> torch.Tensor:
    """Flat elements of one checkpoint tensor, read from a safetensors slice (or from the
    tensor itself: a scalar has no slice)."""
    if isinstance(piece, torch.Tensor):
        return piece.reshape(-1)[torch.tensor(offsets)]
    numel = math.prod(shape) if shape else 1
    if numel <= WHOLE_READ_ELEMENTS or len(shape) < 2:
        return piece[:].reshape(-1)[torch.tensor(offsets)]
    row_size = numel // shape[0]
    rows: dict[int, torch.Tensor] = {}
    values = []
    for offset in offsets:
        row = offset // row_size
        if row not in rows:
            rows[row] = piece[row : row + 1].reshape(-1)
        values.append(rows[row][offset - row * row_size])
    return torch.stack(values)


class ParameterSource(msgspec.Struct, frozen=True):
    """The checkpoint tensors one HF parameter is made of.

    Each entry of ``slices`` lists tensors joined along their first axis.  With ``stacked`` the
    joined slices are stacked along a new first axis (per-expert weights); otherwise there is
    one slice and it is the parameter.
    """

    slices: tuple[tuple[str, ...], ...]
    stacked: bool = False


def _slice_shape(shapes: list[tuple[int, ...]]) -> tuple[int, ...]:
    if len(shapes) == 1:
        return shapes[0]
    return (sum(shape[0] for shape in shapes), *shapes[0][1:])


def _strided_sample(
    source: ParameterSource, pieces: dict
) -> tuple[tuple, torch.Tensor]:
    """The parameter's shape and the values HF samples from it, read from safetensors slices
    of the tensors it is made of."""
    shapes = {
        key: tuple(piece.shape)
        if isinstance(piece, torch.Tensor)
        else tuple(piece.get_shape())
        for key, piece in pieces.items()
    }
    inner = _slice_shape([shapes[key] for key in source.slices[0]])
    shape = (len(source.slices), *inner) if source.stacked else inner
    inner_numel = math.prod(inner) if inner else 1
    numel = inner_numel * (len(source.slices) if source.stacked else 1)
    wanted = list(range(0, numel, max(1, numel // KEY_SPACE_SAMPLES)))
    wanted = wanted[:KEY_SPACE_SAMPLES]
    # Which tensor holds each wanted element, and where; one read per tensor.
    reads: dict[str, list[tuple[int, int]]] = {}
    for position, index in enumerate(wanted):
        which, offset = divmod(index, inner_numel)
        for key in source.slices[which]:
            size = math.prod(shapes[key]) if shapes[key] else 1
            if offset < size:
                reads.setdefault(key, []).append((position, offset))
                break
            offset -= size
    values: list = [None] * len(wanted)
    for key, places in reads.items():
        found = _read_elements(
            pieces[key], shapes[key], [offset for _, offset in places]
        )
        for (position, _), value in zip(places, found):
            values[position] = value
    return shape, torch.stack(values)


def checkpoint_keys(model_path: str) -> list[str]:
    return sorted(weight_files(model_path))


def checkpoint_key_space(
    model_path: str, parameters: dict[str, ParameterSource]
) -> str:
    """HF's ``memory_key_space()`` computed from the checkpoint files.

    ``parameters`` maps each parameter's name inside the language model to the checkpoint
    tensors that make it.  The digest equals HF's when the mapping reproduces HF's parameters;
    any other checkpoint layout (quantised, legacy names) still gets a stable fingerprint, and
    with it a store of its own.
    """
    from safetensors import safe_open

    if not parameters:
        raise ValueError(
            f"{model_path}: no checkpoint tensor belongs to the language model; the "
            "backbone adapter does not know this checkpoint's key names"
        )
    files = weight_files(model_path)
    digest = hashlib.sha256()
    handles: dict[str, Any] = {}
    for name in sorted(parameters):
        source = parameters[name]
        pieces = {}
        for key in (key for joined in source.slices for key in joined):
            path = files[key]
            if path not in handles:
                handles[path] = safe_open(path, "pt")
            piece = handles[path].get_slice(key)
            # Quantised checkpoints carry scalar scales; safetensors cannot slice a scalar.
            if not piece.get_shape():
                piece = handles[path].get_tensor(key)
            pieces[key] = piece
        shape, sample = _strided_sample(source, pieces)
        digest.update(f"{name}:{shape}:".encode())
        digest.update(sample.to(torch.bfloat16).float().cpu().numpy().tobytes())
    return digest.hexdigest()


def checkpoint_identity(directory, language_key_space: str) -> str:
    """Namespace projected memories by the same input conventions as the V17 HF reader."""
    digest = hashlib.sha256(language_key_space.encode())
    config = directory.config.get_text_config().to_dict()
    for key in ("_name_or_path", "_commit_hash", "transformers_version", directory.module.CONFIG_ATTRIBUTE,
                "dtype", "auto_map", "architectures"):
        config.pop(key, None)
    digest.update(json.dumps(config, sort_keys=True, default=str).encode())
    for name in ("tokenizer.json", "tokenizer_config.json", "tokenizer.model", "vocab.json", "merges.txt",
                 "preprocessor_config.json", "processor_config.json", "video_preprocessor_config.json",
                 "chat_template.jinja"):
        path = Path(directory.path) / name
        if path.is_file():
            digest.update(name.encode())
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    revision = getattr(directory.config, "_commit_hash", None)
    if revision:
        digest.update(revision.encode())
    return digest.hexdigest()


def storage_options(
    options: dict, *, package: str, key_space: str, home: Optional[str]
) -> dict:
    """The options with the store named and placed as the server does.

    A store without a namespace is named after the weights, as HF names it.  A durable store
    without a path lives under ``home`` (SGLANG_V17_MEMORY_HOME) when one is given.
    """
    options = dict(options)
    if options["namespace"] is None:
        options["namespace"] = f"{package}-{key_space[:16]}"
    if options["lifecycle"] == "auto" and options["storage_path"] is None and home:
        options["storage_path"] = str(Path(home) / quote(options["namespace"], safe=""))
    return options


# ===== The stand-in model =====


class _Language:
    """What HF's backbone functions read from ``memory_language_model()``."""

    def __init__(self, rotary_emb: Optional[nn.Module]):
        self.rotary_emb = rotary_emb


class Host:
    """The model object of HF's ``MemoryRuntime``, without the backbone."""

    def __init__(
        self,
        *,
        directory: V17Directory,
        options: dict,
        rotary_emb: Optional[nn.Module],
        key_space: str,
        device,
        clock=None,
        live_state: Optional[Callable] = None,
    ):
        self.config = directory.config
        self._path = directory.path
        self._module = directory.module
        self.device = torch.device(device)
        self.memory_options = options
        self.memory_clock = clock
        self._architecture = directory.architecture
        self._language = _Language(rotary_emb)
        self._v16_legacy_key_space = key_space
        self._key_space = checkpoint_identity(directory, key_space)
        self._tokenizer = None
        self._tried_tokenizer = False
        self._live_state = live_state
        text = self.config.get_text_config()
        kind = self._architecture.memory_layer_kind
        self.memory_layers = tuple(
            index for index, layer in enumerate(text.layer_types) if layer == kind
        )
        self.memory_position_axes = self._architecture.memory_position_axes

    # ----- what MemoryRuntime calls -----

    def memory_language_model(self) -> _Language:
        return self._language

    def memory_key_space(self) -> str:
        return self._key_space

    @property
    def memory_tokenizer(self):
        if not self._tried_tokenizer:
            from transformers import AutoTokenizer
            try:
                self._tokenizer = AutoTokenizer.from_pretrained(self._path, trust_remote_code=True, local_files_only=True)
            except (OSError, ValueError, KeyError) as exc:
                logger.warning("V17 tokenizer unavailable for interpreting natural-language memory queries: %s", exc)
            self._tried_tokenizer = True
        return self._tokenizer

    def memory_turn_starts(self) -> frozenset:
        return self._module.turn_start_ids(self._path)

    def memory_rotate(
        self, states: torch.Tensor, positions: torch.Tensor
    ) -> torch.Tensor:
        return self._architecture.memory_rotate(self, states, positions)

    def memory_key_scale(self) -> float:
        return self._architecture.memory_key_scale(self)

    def memory_rotary_layout(self):
        return self._architecture.memory_rotary_layout(self)

    def memory_recurrent_layout(self):
        return self._architecture.memory_recurrent_layout(self)

    def _recurrent_layers(self) -> tuple[int, ...]:
        return self._architecture._recurrent_layers(self)

    def memory_vision_merge(self) -> int:
        return self._architecture.memory_vision_merge(self)

    def memory_null_logits(self, layer: int) -> None:
        # A learned sink is part of the local log-sum-exp the engine hands the manager.
        return None

    def memory_recurrent_state(self, cache, layer: int):
        return self._live_state(cache, layer)
