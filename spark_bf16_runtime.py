"""Pure-BF16 Spark-X2.6-4B runtime, tokenizer encoding, SDPA hook, and loss primitives.

Strictly enforces clean pure-BF16 loading from pinned `XHToken/Spark-X2.6-4B`
(`revision=64ca8f2a295b8ceb2757b9d4749a6558c4759e5b`) with zero NF4 quantization,
exact publisher hybrid global/sliding-window mask preservation under SDPA, and
memory-lean supervised-position logit computation.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint
from transformers import AutoModelForCausalLM, AutoTokenizer

REPO_ID = "XHToken/Spark-X2.6-4B"
PINNED_REVISION = "64ca8f2a295b8ceb2757b9d4749a6558c4759e5b"
LORA_TARGETS = ["q_k_v_proj", "g_proj", "out_proj", "gate_proj", "up_proj", "down_proj"]

THINK_OPEN_ID = 3   # <think>
THINK_CLOSE_ID = 4  # </think>
EOS_ID = 1          # <｜end▁of▁sentence｜>
PAD_ID = 2          # <|endoftext|>


_SW_BOOL_MASK_CACHE: dict[tuple[torch.device, int, int], torch.Tensor] = {}


def _get_sliding_bool_mask(device: torch.device, seq_len: int, window: int) -> torch.Tensor:
    key = (device, seq_len, window)
    cached = _SW_BOOL_MASK_CACHE.get(key)
    if cached is not None:
        return cached
    if len(_SW_BOOL_MASK_CACHE) > 16:
        _SW_BOOL_MASK_CACHE.clear()
    idx = torch.arange(seq_len, device=device)
    diff = idx[:, None] - idx[None, :]
    mask = ((diff >= 0) & (diff < window)).view(1, 1, seq_len, seq_len)
    _SW_BOOL_MASK_CACHE[key] = mask
    return mask


def sdpa_attention(
    module: Any,
    query: torch.Tensor,
    key: torch.Tensor,
    value: torch.Tensor,
    attention_mask: torch.Tensor | None = None,
    scaling: float | None = None,
    dropout: float = 0.0,
    **kwargs: Any,
) -> tuple[torch.Tensor, None]:
    """Publisher-equivalent SDPA using native GQA Flash/Cutlass fastpath on right-padded training."""
    groups = module.num_key_value_groups
    seq_q = query.shape[-2]
    seq_k = key.shape[-2]
    if attention_mask is None and seq_q == seq_k and seq_q > 1:
        sw = getattr(module, "sliding_window", None)
        if sw is None:
            out = F.scaled_dot_product_attention(
                query,
                key,
                value,
                is_causal=True,
                dropout_p=dropout,
                scale=scaling,
                enable_gqa=(groups != 1),
            )
            return out, None
        sw_mask = _get_sliding_bool_mask(query.device, seq_q, int(sw))
        out = F.scaled_dot_product_attention(
            query,
            key,
            value,
            attn_mask=sw_mask,
            dropout_p=dropout,
            scale=scaling,
            enable_gqa=(groups != 1),
        )
        return out, None

    if groups != 1:
        key = (
            key[:, :, None]
            .expand(-1, -1, groups, -1, -1)
            .reshape(key.shape[0], key.shape[1] * groups, key.shape[2], key.shape[3])
        )
        value = (
            value[:, :, None]
            .expand(-1, -1, groups, -1, -1)
            .reshape(value.shape[0], value.shape[1] * groups, value.shape[2], value.shape[3])
        )
    mask = attention_mask[:, :, :, : key.shape[-2]].to(query.dtype) if attention_mask is not None else None
    out = F.scaled_dot_product_attention(
        query, key, value, attn_mask=mask, dropout_p=dropout, scale=scaling
    )
    return out, None


def install_sdpa(model: Any) -> None:
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    mod = sys.modules[type(base.model.layers[0].self_attn).__module__]
    if not hasattr(mod, "eager_attention_forward"):
        raise RuntimeError("Spark attention module missing eager_attention_forward")
    mod.eager_attention_forward = sdpa_attention


def grouped_view_attention(
    module: Any,
    query: torch.Tensor,
    key: torch.Tensor,
    value: torch.Tensor,
    attention_mask: torch.Tensor | None = None,
    scaling: float | None = None,
    dropout: float = 0.0,
    **kwargs: Any,
) -> tuple[torch.Tensor, None]:
    """One-token KV-head stride-zero view for fast GQA decode; prefill uses sdpa_attention."""
    if query.shape[-2] != 1 or module.num_key_value_groups == 1:
        return sdpa_attention(
            module, query, key, value, attention_mask=attention_mask, scaling=scaling, dropout=dropout, **kwargs
        )
    batch, kv_heads, length, dim = key.shape
    groups = module.num_key_value_groups
    q = query.reshape(batch * kv_heads, groups, 1, dim)
    k = key.reshape(batch * kv_heads, 1, length, dim).expand(-1, groups, -1, -1)
    v = value.reshape(batch * kv_heads, 1, length, dim).expand(-1, groups, -1, -1)
    mask = None
    if attention_mask is not None:
        mask = attention_mask[:, :, :, :length].to(query.dtype)
        if mask.shape[1] == 1:
            mask = mask.expand(batch, kv_heads, 1, length).reshape(batch * kv_heads, 1, 1, length)
        else:
            mask = mask.expand(batch, kv_heads * groups, 1, length).reshape(batch * kv_heads, groups, 1, length)
    out = F.scaled_dot_product_attention(q, k, v, attn_mask=mask, dropout_p=dropout, scale=scaling)
    return out.reshape(batch, kv_heads * groups, 1, dim), None


def prepare_clean_bf16_model_dir(source_dir: Path, view_dir: Path) -> Path:
    """Create a clean BF16 view directory where `modeling_spark.py` casts activations to `torch.bfloat16`.

    Avoids touching PEFT-wrapped `.mlp.gate_proj.weight` while leaving `source_dir` 100% untouched.
    """
    view_dir.mkdir(parents=True, exist_ok=True)
    orig_code = (source_dir / "modeling_spark.py").read_text(encoding="utf-8")
    needle = "hidden_states.to(self.mlp.gate_proj.weight.dtype)"
    if needle in orig_code:
        patched_code = orig_code.replace(needle, "hidden_states.to(torch.bfloat16)")
    else:
        patched_code = orig_code

    for item in source_dir.iterdir():
        if item.name == "modeling_spark.py" or item.name.startswith("."):
            continue
        dest = view_dir / item.name
        if not dest.exists():
            try:
                dest.symlink_to(item.resolve())
            except OSError:
                if item.is_file():
                    shutil.copy2(item, dest)
    (view_dir / "modeling_spark.py").write_text(patched_code, encoding="utf-8")
    return view_dir


def resolve_spark_model_dir(local_or_cache_dir: str | Path | None = None, work_dir: Path | None = None) -> Path:
    """Resolve local Spark-X2.6-4B directory or download pinned revision via huggingface_hub."""
    if local_or_cache_dir is not None and Path(local_or_cache_dir).is_dir() and (Path(local_or_cache_dir) / "config.json").is_file():
        src = Path(local_or_cache_dir)
    else:
        from huggingface_hub import snapshot_download
        dl = snapshot_download(
            repo_id=REPO_ID,
            revision=PINNED_REVISION,
            cache_dir=str(local_or_cache_dir) if local_or_cache_dir else None,
        )
        src = Path(dl)

    if work_dir is not None:
        return prepare_clean_bf16_model_dir(src, work_dir / "spark_bf16_view")
    return src


def load_pure_bf16_base(
    model_dir: Path,
    *,
    for_training: bool = True,
    device_map: Any = None,
) -> Any:
    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    if device_map is None:
        device_map = {"": 0}
    model = AutoModelForCausalLM.from_pretrained(
        str(model_dir),
        trust_remote_code=True,
        local_files_only=True,
        dtype=torch.bfloat16,
        device_map=device_map,
    )
    install_sdpa(model)
    if for_training:
        model.config.use_cache = False
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        model.enable_input_require_grads()
    else:
        model.config.use_cache = True
        model.eval()
    return model


def format_prompt_text(
    tokenizer: Any,
    prompt_messages: list[dict[str, Any]],
    *,
    enable_thinking: bool,
    reasoning_effort: str = "low",
) -> str:
    kwargs: dict[str, Any] = {
        "tokenize": False,
        "add_generation_prompt": True,
        "enable_thinking": enable_thinking,
    }
    if enable_thinking:
        kwargs["reasoning_effort"] = reasoning_effort
    return tokenizer.apply_chat_template(prompt_messages, **kwargs)


def encode_spark_example(
    tokenizer: Any,
    row: dict[str, Any],
    *,
    max_seq_len: int = 8192,
) -> dict[str, Any]:
    """Encode a dual-view Corpus-v2 row into exact prompt-masked `input_ids` and `labels`."""
    msgs = deepcopy(row["messages"])
    if msgs[-1]["role"] != "assistant":
        raise ValueError(f"Row {row.get('id')} missing final assistant message")

    enable_thinking = bool(row.get("enable_thinking", False))
    effort = row.get("reasoning_effort") or "low"
    if enable_thinking:
        msgs[-1]["reasoning_content"] = row.get("reasoning_content", "")
    else:
        msgs[-1].pop("reasoning_content", None)

    prompt_str = format_prompt_text(
        tokenizer, msgs[:-1], enable_thinking=enable_thinking, reasoning_effort=effort
    )
    complete_kwargs: dict[str, Any] = {"tokenize": False, "enable_thinking": enable_thinking}
    if enable_thinking:
        complete_kwargs["reasoning_effort"] = effort
    complete_str = tokenizer.apply_chat_template(msgs, **complete_kwargs)

    prompt_ids = tokenizer(prompt_str, add_special_tokens=False)["input_ids"]
    complete_ids = tokenizer(complete_str, add_special_tokens=False)["input_ids"]

    if complete_ids[: len(prompt_ids)] != prompt_ids:
        raise RuntimeError(f"Prefix token mismatch on row {row.get('id')}")
    if not (0 < len(prompt_ids) < len(complete_ids)):
        raise RuntimeError(f"Empty prompt or target on row {row.get('id')}")
    if complete_ids[-1] != tokenizer.eos_token_id:
        raise RuntimeError(f"Missing EOS token on row {row.get('id')}")
    if len(complete_ids) > max_seq_len:
        raise RuntimeError(f"Row {row.get('id')} exceeds max_seq_len ({len(complete_ids)} > {max_seq_len}); refusing truncation")

    labels = [-100] * len(prompt_ids) + complete_ids[len(prompt_ids) :]
    return {
        "id": row["id"],
        "role": row["role"],
        "domain_expert": row.get("domain_expert", ""),
        "input_ids": complete_ids,
        "prompt_len": len(prompt_ids),
        "target_len": len(complete_ids) - len(prompt_ids),
        "labels": labels,
    }


def get_causal_and_head_weight(model: Any) -> tuple[Any, torch.Tensor]:
    causal = model.get_base_model() if hasattr(model, "get_base_model") else model
    weight = causal.model.embedding.weight if causal.config.tie_word_embeddings else causal.lm_head.weight
    return causal, weight


def compute_valid_hidden_and_targets(
    model: Any,
    input_ids: torch.Tensor,
    attention_mask: torch.Tensor | None,
    labels: torch.Tensor,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Run forward pass and extract `(valid_hidden, valid_targets, lm_head_weight)` on supervised positions."""
    causal, head_weight = get_causal_and_head_weight(model)
    # Note: Call `model.model(...)` if PEFT wraps `causal`, so active LoRA adapters are applied!
    backbone = model.base_model.model.model if hasattr(model, "base_model") and hasattr(model.base_model, "model") else causal.model
    shifted_targets = labels[:, 1:]
    valid_mask = shifted_targets != -100
    if int(valid_mask.sum()) == 0:
        raise ValueError("Batch contains zero supervised target tokens")

    with torch.autocast("cuda", dtype=torch.bfloat16):
        fast_mask_dict = {"full_attention": None, "sliding_attention": None}
        outputs = backbone(input_ids=input_ids, attention_mask=fast_mask_dict, use_cache=False)
        valid_hidden = outputs.last_hidden_state[:, :-1, :][valid_mask]
    valid_targets = shifted_targets[valid_mask]
    return valid_hidden, valid_targets, head_weight


def compute_chunked_ce_loss(
    model: Any,
    input_ids: torch.Tensor,
    attention_mask: torch.Tensor | None,
    labels: torch.Tensor,
    num_items_in_batch: int | None = None,
    chunk_size: int = 1024,
) -> torch.Tensor:
    valid_hidden, valid_targets, head_weight = compute_valid_hidden_and_targets(
        model, input_ids, attention_mask, labels
    )
    count = int(valid_targets.shape[0])

    def _chunk_ce(h_slice: torch.Tensor, t_slice: torch.Tensor) -> torch.Tensor:
        logits = F.linear(h_slice, head_weight)
        return F.cross_entropy(logits.float(), t_slice, reduction="sum")

    total = valid_hidden.new_zeros((), dtype=torch.float32)
    for start in range(0, count, chunk_size):
        total = total + checkpoint(
            _chunk_ce,
            valid_hidden[start : start + chunk_size],
            valid_targets[start : start + chunk_size],
            use_reentrant=False,
        )
    denom = count if num_items_in_batch is None else max(1, int(num_items_in_batch))
    return total / denom


def stamp_portable_adapter_config(adapter_dir: Path) -> None:
    """Stamp canonical upstream `base_model_name_or_path` and `revision` into `adapter_config.json`."""
    cfg_path = adapter_dir / "adapter_config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Missing adapter_config.json in {adapter_dir}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["base_model_name_or_path"] = REPO_ID
    cfg["revision"] = PINNED_REVISION
    cfg_path.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")

