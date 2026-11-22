#!/usr/bin/env python3
"""Production Pure-BF16 Spark-X2.6-4B Inference Server & Hindsight 1.2.1+ Gateway.

Features:
  - Pure-BF16 weights (either `--merged-model` or `--model-dir` + `--adapter` with
    `merge_and_unload(safe_merge=True)`), zero NF4 quantization noise.
  - Grouped-view GQA decode (`grouped_view_attention`), pre-selected RMSNorm weights
    (`select_cached_norm_weights`), block-allocated `CapacityDynamicLayer` KV cache,
    and 512-token chunked prefill.
  - `PriorityWaveBatcher`: dual-lane (`foreground` vs `background`) continuous wave
    batching where foreground `reflect` calls (`query_rewrite`, `followup_call`,
    `closing_answer`, `structured_final`) preempt queued background `retain` /
    `consolidation` waves while active waves finish cleanly with 0 HTTP 502 drops.
  - `PrefixTokenCache`: LRU cache avoiding redundant Jinja chat-template rendering
    and BPE tokenization across repeated Hindsight system prompts.
  - Two-Phase Role-Gated `<think>` (`<= 180` tokens, stop on token `4` `</think>`)
    -> XGrammar `compile_ordered_union` constrained JSON decoding.
  - Integrated `hindsight_writer_gateway`: DeltaOperationList required-`op` schema
    hardening, `native_postcheck`, `retain_guard` non-destructive fact repair, and
    1-shot targeted Critic Retry.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from contextlib import nullcontext
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

PROD_DIR = Path(__file__).resolve().parent
QUAL_DIR = PROD_DIR.parent
_extra_paths = [
    x.strip()
    for x in os.environ.get("SPARK_EXTRA_PYTHONPATH", "").split(os.pathsep)
    if x.strip()
]
for p in (*_extra_paths, str(QUAL_DIR), str(PROD_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from hindsight_writer_gateway import (
    GatewayBranchTelemetry,
    MAX_CRITIC_RETRIES,
    build_critic_retry_messages,
    classify_request_priority,
    infer_hindsight_role,
    postprocess_and_verify,
    resolve_gateway_turn,
    should_enable_thinking,
    upgrade_delta_schema_if_needed,
)


def is_client_ip_allowed(ip_str: str, allow_private_lan: bool = True) -> bool:
    """Allow loopback always, and RFC1918 private LAN addresses when `allow_private_lan` is True."""
    try:
        addr = ipaddress.ip_address(ip_str)
        if addr.is_loopback:
            return True
        if allow_private_lan and addr.is_private:
            return True
        return False
    except ValueError:
        return False


def build_gateway_http_response(
    *,
    model_name: str,
    input_tokens: int,
    completion_tokens: int,
    outcome: dict[str, Any],
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """Map a `resolve_gateway_turn` outcome to (http_status, extra_headers, json_body)."""
    v_status = outcome["verification_status"]
    headers = {
        "X-Spark-Verification-Status": v_status,
        "X-Spark-Persist-Allowed": "true" if outcome["persist_allowed"] else "false",
    }
    if outcome.get("review_record_id"):
        headers["X-Spark-Review-Record-Id"] = str(outcome["review_record_id"])
    spark_meta = {
        "status": v_status,
        "persist_allowed": outcome["persist_allowed"],
        "provisional_review_required": outcome["provisional_review_required"],
        "review_ledger_recorded": bool(outcome.get("review_ledger_recorded", False)),
        "review_record_id": outcome.get("review_record_id"),
        "selected_attempt": outcome["selected_attempt"],
        "attempt_count": outcome["attempt_count"],
        "critic_retried": outcome["critic_retried"],
        "confirmed_violations": outcome["confirmed_violations"],
        "uncertain_issues": outcome["uncertain_issues"],
        "repairs_applied": outcome["repairs_applied"],
    }
    if outcome["http_status"] == 200 and outcome["persist_allowed"]:
        msg_out: dict[str, Any] = {"role": "assistant", "content": outcome["content"]}
        if outcome.get("reasoning_content"):
            msg_out["reasoning_content"] = outcome["reasoning_content"]
        body = {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": [{"index": 0, "finish_reason": outcome["finish_reason"], "message": msg_out}],
            "usage": {
                "prompt_tokens": input_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": input_tokens + completion_tokens,
            },
            "spark_verification": spark_meta,
        }
        return 200, headers, body

    if outcome["http_status"] == 503 or v_status == "rejected_ledger_persistence_failure":
        return (
            503,
            headers,
            {
                "error": {
                    "type": "review_ledger_unavailable",
                    "code": "ledger_persistence_failed",
                    "message": (
                        "Gateway refused provisional persistence because durable review ledger fsync failed: "
                        + str(outcome.get("ledger_error") or "review_ledger_write_error")
                    ),
                },
                "spark_verification": spark_meta,
            },
        )

    if outcome["http_status"] == 502 or v_status == "rejected_schema":
        return (
            502,
            headers,
            {
                "error": {
                    "type": "invalid_structured_output",
                    "code": "schema_validation_failed",
                    "message": f"Model generation failed schema validation: {outcome.get('schema_error')}",
                },
                "spark_verification": spark_meta,
            },
        )

    return (
        422,
        headers,
        {
            "error": {
                "type": "fidelity_validation_failed",
                "code": "confirmed_fidelity_violation",
                "message": (
                    "Gateway refused response after bounded critic retry due to unresolved confirmed fidelity/contract violation(s): "
                    + "; ".join(outcome["confirmed_violations"])
                ),
            },
            "spark_verification": spark_meta,
        },
    )


class BatchJob:
    """Thread-safe handle for a single HTTP completion request inside a GPU wave."""

    def __init__(
        self,
        payload: Any,
        key: tuple[Any, ...],
        cancelled: Callable[[], bool],
        priority: str = "foreground",
    ) -> None:
        self.payload = payload
        self.key = key
        self.cancelled = cancelled
        self.priority = priority
        self.enqueued = time.monotonic()
        self.started = threading.Event()
        self.done = threading.Event()
        self.started_at: float | None = None
        self.value: Any = None
        self.error: BaseException | None = None
        self.preemptions: int = 0
        self.requeued_in_last_wave: bool = False
        self.saved_phase1: tuple[list[int], str] | None = None
        self._lock = threading.Lock()

    def finish(self, value: Any = None, error: BaseException | None = None) -> bool:
        with self._lock:
            if self.done.is_set():
                return False
            self.value = value
            self.error = error
            self.done.set()
            self.started.set()
            return True

    def result(self) -> Any:
        self.done.wait()
        if self.error is not None:
            raise self.error
        return self.value


class PriorityWaveBatcher:
    """Dual-queue continuous wave batcher with strict foreground preemption."""

    def __init__(
        self,
        run_batch: Callable[[list[BatchJob], str], None],
        *,
        fg_max_rows: int = 8,
        bg_max_rows: int = 4,
        fg_collect_seconds: float = 0.05,
        bg_collect_seconds: float = 0.50,
        fg_grace_seconds: float = 0.04,
        cancelled_result: Callable[[], Any],
        worker_context: Callable[[], Any] = nullcontext,
    ) -> None:
        if fg_max_rows < 1 or bg_max_rows < 1:
            raise ValueError("Batch sizes must be positive integers")
        self.run_batch = run_batch
        self.fg_max_rows = fg_max_rows
        self.bg_max_rows = bg_max_rows
        self.fg_collect_seconds = max(0.0, float(fg_collect_seconds))
        self.bg_collect_seconds = max(0.0, float(bg_collect_seconds))
        self.fg_grace_seconds = max(0.0, float(fg_grace_seconds))
        self.cancelled_result = cancelled_result
        self.worker_context = worker_context

        self._condition = threading.Condition()
        self._fg_queue: deque[BatchJob] = deque()
        self._bg_queue: deque[BatchJob] = deque()
        self._last_fg_done: float = 0.0
        self._closing = False
        self.stats = {
            "fg_batches": 0,
            "bg_batches": 0,
            "fg_rows": 0,
            "bg_rows": 0,
            "fg_preemptions": 0,
            "bg_midwave_yields": 0,
        }
        self._thread = threading.Thread(
            target=self._work, name="spark-prod-priority-worker", daemon=True
        )
        self._thread.start()

    def has_foreground_waiting(self) -> bool:
        with self._condition:
            return bool(self._fg_queue)

    def requeue_background_front(self, jobs: list[BatchJob]) -> None:
        if not jobs:
            return
        with self._condition:
            for job in reversed(jobs):
                job.preemptions += 1
                job.requeued_in_last_wave = True
                self._bg_queue.appendleft(job)
            self.stats["bg_rows"] = max(0, self.stats["bg_rows"] - len(jobs))
            self.stats["fg_preemptions"] += 1
            self.stats["bg_midwave_yields"] += 1
            self._condition.notify_all()

    def submit(
        self,
        payload: Any,
        key: tuple[Any, ...],
        cancelled: Callable[[], bool],
        *,
        priority: str = "foreground",
    ) -> BatchJob:
        lane = "foreground" if priority == "foreground" else "background"
        job = BatchJob(payload, key, cancelled, priority=lane)
        with self._condition:
            if self._closing:
                raise RuntimeError("PriorityWaveBatcher is shutting down")
            if lane == "foreground":
                self._fg_queue.append(job)
            else:
                self._bg_queue.append(job)
            self._condition.notify()
        return job

    def close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        self._thread.join()

    def _prune_cancelled(self, q: deque[BatchJob]) -> deque[BatchJob]:
        live: deque[BatchJob] = deque()
        for job in q:
            try:
                if job.cancelled():
                    job.finish(self.cancelled_result())
                else:
                    live.append(job)
            except Exception as exc:
                job.finish(error=exc)
        return live

    def _take_batch(self) -> tuple[list[BatchJob], str] | None:
        with self._condition:
            while True:
                while not self._fg_queue and not self._bg_queue:
                    if self._closing:
                        return None
                    self._condition.wait()

                self._fg_queue = self._prune_cancelled(self._fg_queue)
                self._bg_queue = self._prune_cancelled(self._bg_queue)
                if not self._fg_queue and not self._bg_queue:
                    continue

                if not self._fg_queue and self._bg_queue and not self._closing:
                    grace_rem = self._last_fg_done + self.fg_grace_seconds - time.monotonic()
                    if grace_rem > 0:
                        self._condition.wait(grace_rem)
                        continue

                # Foreground strictly preempts queued background waves!
                if self._fg_queue:
                    lane = "foreground"
                    active_q = self._fg_queue
                    max_rows = self.fg_max_rows
                    collect_sec = self.fg_collect_seconds
                    had_bg_waiting = bool(self._bg_queue)
                else:
                    lane = "background"
                    active_q = self._bg_queue
                    max_rows = self.bg_max_rows
                    collect_sec = self.bg_collect_seconds
                    had_bg_waiting = False

                first = active_q[0]
                compatible = [j for j in active_q if j.key == first.key]
                remaining = first.enqueued + collect_sec - time.monotonic()
                if len(compatible) < max_rows and remaining > 0 and not self._closing:
                    # Wait briefly for wave coalescing; wake immediately if a foreground job arrives!
                    self._condition.wait(min(remaining, 0.02))
                    continue

                batch = compatible[:max_rows]
                chosen = set(batch)
                if lane == "foreground":
                    self._fg_queue = deque(j for j in active_q if j not in chosen)
                    self.stats["fg_batches"] += 1
                    self.stats["fg_rows"] += len(batch)
                    if had_bg_waiting:
                        self.stats["fg_preemptions"] += 1
                else:
                    self._bg_queue = deque(j for j in active_q if j not in chosen)
                    self.stats["bg_batches"] += 1
                    self.stats["bg_rows"] += len(batch)
                return batch, lane

    def _work(self) -> None:
        while (item := self._take_batch()) is not None:
            batch, lane = item
            with self.worker_context():
                now = time.monotonic()
                for job in batch:
                    job.requeued_in_last_wave = False
                    job.started_at = now
                    job.started.set()
                try:
                    self.run_batch(batch, lane)
                    if lane == "foreground":
                        with self._condition:
                            self._last_fg_done = time.monotonic()
                    if any(not job.done.is_set() and not job.requeued_in_last_wave for job in batch):
                        raise RuntimeError("Wave returned without completing or requeuing every row")
                except Exception as exc:
                    msg = f"{type(exc).__name__}: {exc}"
                    for job in batch:
                        if not job.requeued_in_last_wave:
                            job.finish(error=RuntimeError(msg))


class PrefixTokenCache:
    """Thread-safe LRU cache for tokenized system prefixes and full prompts."""

    def __init__(self, max_entries: int = 256) -> None:
        self.max_entries = max_entries
        self._store: OrderedDict[str, list[int]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def encode_messages(
        self,
        tokenizer: Any,
        messages: list[dict[str, str]],
        *,
        enable_thinking: bool,
        reasoning_effort: str = "low",
    ) -> list[int]:
        """Cache tokenized system prefix and tokenize only the dynamic user suffix when possible."""
        if len(messages) >= 2 and messages[0]["role"] == "system":
            sys_msg = messages[0]
            sys_key = hashlib.sha256(
                json.dumps(
                    {"s": sys_msg["content"], "t": enable_thinking, "e": reasoning_effort},
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()

            with self._lock:
                prefix_ids = self._store.get(sys_key)
                if prefix_ids is not None:
                    self._store.move_to_end(sys_key)
                    self.hits += 1

            if prefix_ids is None:
                # Render system + sentinel user, split before sentinel to verify exact BPE boundary
                sentinel = "<<<__SPARK_PREFIX_SPLIT_99182__>>>"
                probe_msgs = [sys_msg, {"role": "user", "content": sentinel}]
                kw: dict[str, Any] = {
                    "tokenize": False,
                    "add_generation_prompt": True,
                    "enable_thinking": enable_thinking,
                }
                if enable_thinking:
                    kw["reasoning_effort"] = reasoning_effort
                rendered_probe = tokenizer.apply_chat_template(probe_msgs, **kw)
                head_text, sep, _ = rendered_probe.partition(sentinel)
                if sep:
                    computed_prefix = tokenizer(head_text, add_special_tokens=False)["input_ids"]
                    with self._lock:
                        self.misses += 1
                        self._store[sys_key] = computed_prefix
                        if len(self._store) > self.max_entries:
                            self._store.popitem(last=False)
                    prefix_ids = computed_prefix

            if prefix_ids is not None and len(messages) == 2 and messages[1]["role"] == "user":
                sentinel = "<<<__SPARK_PREFIX_SPLIT_99182__>>>"
                kw2: dict[str, Any] = {
                    "tokenize": False,
                    "add_generation_prompt": True,
                    "enable_thinking": enable_thinking,
                }
                if enable_thinking:
                    kw2["reasoning_effort"] = reasoning_effort
                rendered_probe = tokenizer.apply_chat_template(
                    [sys_msg, {"role": "user", "content": sentinel}], **kw2
                )
                _, sep, tail_template = rendered_probe.partition(sentinel)
                if sep:
                    suffix_str = messages[1]["content"] + tail_template
                    suffix_ids = tokenizer(suffix_str, add_special_tokens=False)["input_ids"]
                    return prefix_ids + suffix_ids

        # Fallback: full template render + tokenize
        kw_full: dict[str, Any] = {
            "tokenize": False,
            "add_generation_prompt": True,
            "enable_thinking": enable_thinking,
        }
        if enable_thinking:
            kw_full["reasoning_effort"] = reasoning_effort
        prompt_str = tokenizer.apply_chat_template(messages, **kw_full)
        return tokenizer(prompt_str, add_special_tokens=False)["input_ids"]

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._store), "hits": self.hits, "misses": self.misses}


class HighBacklogHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", type=Path, help="Base Spark-X2.6-4B directory (when using --adapter)")
    p.add_argument("--adapter", type=Path, default=None, help="Pure-BF16 rsLoRA adapter to merge in memory")
    p.add_argument("--merged-model", type=Path, default=None, help="Pre-merged pure-BF16 model directory")
    p.add_argument("--work-dir", type=Path, default=Path(tempfile.gettempdir()) / "spark-prod-server-work")
    p.add_argument("--output", type=Path, required=True, help="Fresh directory for server config & logs")
    p.add_argument("--host", default="127.0.0.1", help="Bind host (pass explicit LAN IP or 0.0.0.0 when serving peer hosts)")
    p.add_argument("--port", type=int, default=8099)
    p.add_argument("--loopback-only", action="store_true", help="Restrict HTTP clients strictly to loopback (default allows RFC1918 private LAN)")
    p.add_argument("--archive-response-bodies", action="store_true", help="Include final & attempt summaries with response text in requests.jsonl")
    p.add_argument(
        "--model-ids",
        default="samartomar/spark-x2.6-4b-hindsight-1.1,samartomar/spark-x2.6-4b-hindsight-1.0,hindsight-spark-prod-v1,hindsight-spark-v14-merged,hindsight-spark-v13-merged,hindsight-spark-v4",
        help="Comma-separated OpenAI model aliases accepted by this endpoint",
    )
    _default_prof = PROD_DIR / "order_profile.json"
    p.add_argument(
        "--grammar-order-profile",
        type=Path,
        default=_default_prof if _default_prof.exists() else None,
        help="Optional XGrammar key-order profile JSON (auto-uses ./order_profile.json when present)",
    )
    p.add_argument("--grammar-any-order", action="store_true")
    p.add_argument("--grammar-max-whitespace-cnt", type=int, default=16)
    p.add_argument("--thinking-policy", choices=["role_gated", "always", "never"], default="role_gated")
    p.add_argument("--max-think-tokens", type=int, default=256)
    p.add_argument("--fg-max-rows", type=int, default=8)
    p.add_argument("--bg-max-rows", type=int, default=4)
    p.add_argument("--fg-collect-seconds", type=float, default=0.05)
    p.add_argument("--bg-collect-seconds", type=float, default=0.50)
    p.add_argument("--gateway-mode", choices=["enabled", "passthrough"], default="enabled")
    p.add_argument("--critic-retries", type=int, default=1, help="Bounded critic retries (capped at MAX_CRITIC_RETRIES=1)")
    p.add_argument("--qualification-activity", action="store_true", default=True)
    args = p.parse_args()
    args.critic_retries = min(max(0, int(args.critic_retries)), MAX_CRITIC_RETRIES)

    if args.merged_model is None and args.model_dir is None:
        p.error("Supply either --merged-model or --model-dir (+ optional --adapter)")

    import torch
    from peft import PeftModel
    from transformers import AutoTokenizer, StoppingCriteria, StoppingCriteriaList
    import xgrammar as xgr

    from ordered_grammar import compile_ordered_union, schema_variants
    from qualification_activity import QualificationActivity
    from schema_contract import parse_output, validate_output, validate_schema
    from spark_batch_generation import BatchGrammar, BatchRows
    from spark_bf16_runtime import (
        EOS_ID,
        THINK_CLOSE_ID,
        grouped_view_attention,
        load_pure_bf16_base,
        resolve_spark_model_dir,
    )
    from spark_cached_norm import select_cached_norm_weights
    from spark_capacity_cache import make_capacity_cache

    args.output.mkdir(parents=True, exist_ok=False)
    model_ids = [m.strip() for m in args.model_ids.split(",") if m.strip()]

    order_profile = None
    order_profile_sha256 = None
    if args.grammar_order_profile is not None:
        raw_prof = args.grammar_order_profile.read_bytes()
        order_profile = json.loads(raw_prof)
        schema_variants({}, order_profile)
        order_profile_sha256 = hashlib.sha256(raw_prof).hexdigest()

    src_dir = args.merged_model if args.merged_model is not None else args.model_dir
    view_dir = resolve_spark_model_dir(src_dir, args.work_dir)
    tokenizer = AutoTokenizer.from_pretrained(str(view_dir), local_files_only=True)
    tokenizer.padding_side = "left"
    tokenizer.pad_token = tokenizer.eos_token
    newline_ids = tokenizer.encode("\n", add_special_tokens=False)
    force_close_think_ids = [newline_ids[0], THINK_CLOSE_ID, newline_ids[0]] if newline_ids else [THINK_CLOSE_ID]

    model = load_pure_bf16_base(view_dir, for_training=False)
    adapter_sha256 = None
    if args.adapter is not None:
        adapter_file = args.adapter / "adapter_model.safetensors"
        adapter_sha256 = hashlib.sha256(adapter_file.read_bytes()).hexdigest()
        model = PeftModel.from_pretrained(model, str(args.adapter), is_trainable=False)
        model = model.merge_and_unload(safe_merge=True)
    model.eval()
    model.config.use_cache = True
    sys.modules[type(model.model.layers[0].self_attn).__module__].eager_attention_forward = grouped_view_attention
    select_cached_norm_weights(model, True)

    compiler = xgr.GrammarCompiler(
        xgr.TokenizerInfo.from_huggingface(tokenizer, vocab_size=model.config.vocab_size)
    )
    grammar_cache: dict[str, Any] = {}
    grammar_lock = threading.Lock()
    prep_lock = threading.Lock()
    log_lock = threading.Lock()
    prefix_cache = PrefixTokenCache(max_entries=256)

    activity = QualificationActivity(
        enabled=args.qualification_activity,
        server_source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )

    def compile_response_grammar(schema: dict[str, Any]) -> Any:
        cache_key = json.dumps(schema, sort_keys=True)
        with grammar_lock:
            cached = grammar_cache.get(cache_key)
        if cached is not None:
            return cached
        if order_profile is not None and not args.grammar_any_order:
            compiled = compile_ordered_union(
                compiler,
                schema,
                order_profile,
                max_whitespace_cnt=args.grammar_max_whitespace_cnt,
            )
        else:
            compiled = compiler.compile_json_schema(
                schema,
                strict_mode=False,
                any_order=args.grammar_any_order,
                max_whitespace_cnt=args.grammar_max_whitespace_cnt,
            )
        with grammar_lock:
            grammar_cache[cache_key] = compiled
        return compiled

    def check_socket_disconnected(conn: socket.socket) -> bool:
        try:
            if select.select([conn], [], [], 0)[0]:
                return conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        except (ConnectionError, OSError):
            return True
        return False

    def cancelled_before_generation() -> tuple[dict[str, Any], dict[str, Any], int]:
        return (
            {"error": {"type": "client_disconnected", "message": "Client disconnected while queued"}},
            {"cancelled": True, "cancellation_stage": "before_generation"},
            502,
        )

    def prepare_job_payload(
        request: dict[str, Any],
        headers_dict: dict[str, str],
        *,
        override_messages: list[dict[str, str]] | None = None,
        override_temp: float | None = None,
        force_foreground: bool = False,
    ) -> dict[str, Any]:
        accepted = {
            "model",
            "messages",
            "temperature",
            "top_p",
            "max_tokens",
            "max_completion_tokens",
            "response_format",
            "stream",
            "n",
            "chat_template_kwargs",
            "enable_thinking",
        }
        extra = set(request) - accepted
        if extra:
            raise ValueError("Unsupported request options: " + ",".join(sorted(extra)))
        if request.get("model") not in model_ids:
            raise ValueError(f"Unknown model: {request.get('model')}")
        if request.get("stream", False) or request.get("n", 1) != 1:
            raise ValueError("Only non-streaming single-completion requests are supported")

        messages = override_messages if override_messages is not None else request.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError("Nonempty text messages required")
        for msg in messages:
            if (
                not isinstance(msg, dict)
                or msg.get("role") not in {"system", "user", "assistant", "tool"}
                or not isinstance(msg.get("content"), str)
            ):
                raise ValueError("Only text system/user/assistant/tool messages supported")

        raw_schema = None
        fmt = request.get("response_format", {"type": "text"})
        if fmt["type"] == "json_object":
            raw_schema = {"type": "object"}
        elif fmt["type"] == "json_schema":
            raw_schema = fmt["json_schema"]["schema"]
            validate_schema(raw_schema)
        elif fmt["type"] != "text":
            raise ValueError("Unsupported response format")

        role = infer_hindsight_role(messages, raw_schema, headers_dict)
        priority = "foreground" if force_foreground else classify_request_priority(role, headers_dict)

        effective_schema = raw_schema
        schema_upgraded = False
        if args.gateway_mode == "enabled" and (
            (raw_schema is not None and raw_schema != {"type": "object"})
            or (raw_schema is None and role in ("retraction", "page_update"))
        ):
            effective_schema, schema_upgraded = upgrade_delta_schema_if_needed(raw_schema, role=role)

        ct_kwargs = request.get("chat_template_kwargs") or {}
        if "enable_thinking" in ct_kwargs:
            explicit_think = ct_kwargs.get("enable_thinking")
        elif "enable_thinking" in request:
            explicit_think = request.get("enable_thinking")
        else:
            explicit_think = None
        # If Hindsight sends its default `{'enable_thinking': False}` and gateway is enabled,
        # apply our role_gated micro-reasoning policy unless header X-Disable-Thinking is set!
        if (
            args.gateway_mode == "enabled"
            and explicit_think is False
            and headers_dict.get("x-force-no-thinking", "").lower() not in ("1", "true")
        ):
            use_thinking = should_enable_thinking(role, args.thinking_policy, explicit_enable=None)
        else:
            use_thinking = should_enable_thinking(role, args.thinking_policy, explicit_enable=explicit_think)

        with prep_lock:
            prompt_ids = prefix_cache.encode_messages(
                tokenizer, messages, enable_thinking=use_thinking, reasoning_effort="low"
            )

        input_count = len(prompt_ids)
        remaining = model.config.max_position_embeddings - input_count - (args.max_think_tokens + 8 if use_thinking else 0)
        if remaining <= 16:
            raise ValueError("Prompt exceeds configured context window")

        if "max_tokens" in request and "max_completion_tokens" in request:
            raise ValueError("Supply one output budget")
        req_budget = request.get("max_completion_tokens", request.get("max_tokens", remaining))
        if isinstance(req_budget, bool) or not isinstance(req_budget, int) or req_budget <= 0:
            raise ValueError("Invalid output budget")
        budget = min(req_budget, remaining)

        temperature = float(override_temp if override_temp is not None else request.get("temperature", 0.0))
        top_p = float(request.get("top_p", 0.95))
        if not (0.0 <= temperature <= 2.0) or not (0.0 < top_p <= 1.0):
            raise ValueError("Invalid sampling values")

        compat_key = (
            request["model"],
            temperature > 0.0,
            round(temperature, 3),
            round(top_p, 3),
            use_thinking,
        )
        return {
            "request": request,
            "messages": messages,
            "role": role,
            "priority": priority,
            "raw_schema": raw_schema,
            "effective_schema": effective_schema,
            "schema_upgraded": schema_upgraded,
            "use_thinking": use_thinking,
            "prompt_ids": prompt_ids,
            "input_count": input_count,
            "budget": budget,
            "temperature": temperature,
            "top_p": top_p,
            "key": compat_key,
        }

    class ForegroundPreemptCriteria(StoppingCriteria):
        """Cooperatively stops a background wave on the next token when foreground work arrives."""

        def __init__(self, should_yield: Callable[[], bool]) -> None:
            self.should_yield = should_yield
            self.preempted = False

        def __call__(self, input_ids: Any, scores: Any, **kwargs: Any) -> Any:
            if self.should_yield():
                self.preempted = True
                return torch.ones(input_ids.shape[0], dtype=torch.bool, device=input_ids.device)
            return torch.zeros(input_ids.shape[0], dtype=torch.bool, device=input_ids.device)

    def generate_wave(jobs: list[BatchJob], batch_id: str, lane: str) -> None:
        live: list[BatchJob] = []
        for j in jobs:
            if j.cancelled():
                j.finish(cancelled_before_generation())
            else:
                live.append(j)
        if not live:
            return

        can_yield_to_fg = (
            lane == "background"
            and all(j.preemptions < 25 and (time.monotonic() - j.enqueued) < 90.0 for j in live)
        )
        should_yield = (
            (lambda: batch_engine.has_foreground_waiting()) if can_yield_to_fg else (lambda: False)
        )

        if should_yield():
            batch_engine.requeue_background_front(live)
            return

        payloads = [j.payload for j in live]
        use_thinking = payloads[0]["use_thinking"]
        temperature = payloads[0]["temperature"]
        top_p = payloads[0]["top_p"]
        began = time.monotonic()
        torch.cuda.reset_peak_memory_stats()

        base_gen_kwargs: dict[str, Any] = {
            "do_sample": temperature > 0.0,
            "top_k": 0,
            "use_cache": True,
            "pad_token_id": EOS_ID,
            "prefill_chunk_size": 512,
        }
        if temperature > 0.0:
            base_gen_kwargs.update(temperature=temperature, top_p=top_p)

        phase1_ids_list: list[list[int]] = [[] for _ in live]
        think_texts: list[str] = ["" for _ in live]

        # Phase 1: Bounded `<think>...</think>` micro-reasoning when enabled
        if use_thinking:
            need_p1_indices: list[int] = []
            for idx, j in enumerate(live):
                if j.saved_phase1 is not None:
                    phase1_ids_list[idx], think_texts[idx] = j.saved_phase1
                else:
                    need_p1_indices.append(idx)

            if need_p1_indices:
                p1_payloads = [payloads[i] for i in need_p1_indices]
                p1_jobs = [live[i] for i in need_p1_indices]
                with prep_lock:
                    p1_enc = tokenizer.pad(
                        [
                            {"input_ids": p["prompt_ids"], "attention_mask": [1] * len(p["prompt_ids"])}
                            for p in p1_payloads
                        ],
                        padding=True,
                        return_tensors="pt",
                    ).to("cuda")
                w1 = p1_enc.input_ids.shape[1]

                def _on_p1_done(sub_i: int, ids: list[int], finish: str, cancelled: bool) -> None:
                    if not cancelled and (not ids or ids[-1] != THINK_CLOSE_ID):
                        ids = ids + force_close_think_ids
                    phase1_ids_list[need_p1_indices[sub_i]] = ids

                rows_p1 = BatchRows(
                    width=w1,
                    eos_token_id=THINK_CLOSE_ID,
                    budgets=[args.max_think_tokens] * len(p1_jobs),
                    cancelled=[j.cancelled for j in p1_jobs],
                    completed=_on_p1_done,
                )
                fg_preempt_p1 = ForegroundPreemptCriteria(should_yield)
                kw1 = dict(
                    base_gen_kwargs,
                    max_new_tokens=args.max_think_tokens,
                    past_key_values=make_capacity_cache(model.config),
                    stopping_criteria=StoppingCriteriaList([rows_p1, fg_preempt_p1]),
                )
                with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
                    model.generate(**p1_enc, **kw1)
                torch.cuda.synchronize()

                with prep_lock:
                    for sub_i, orig_idx in enumerate(need_p1_indices):
                        if rows_p1.done[sub_i] and not p1_jobs[sub_i].cancelled():
                            ids = phase1_ids_list[orig_idx]
                            clean = [t for t in ids if t != THINK_CLOSE_ID]
                            t_str = tokenizer.decode(clean, skip_special_tokens=True).strip()
                            think_texts[orig_idx] = t_str
                            live[orig_idx].saved_phase1 = (ids, t_str)

                if fg_preempt_p1.preempted or should_yield():
                    requeue_p1: list[BatchJob] = []
                    for j in live:
                        if j.done.is_set():
                            continue
                        if j.cancelled():
                            j.finish(cancelled_before_generation())
                        else:
                            requeue_p1.append(j)
                    batch_engine.requeue_background_front(requeue_p1)
                    return

        if should_yield():
            requeue_mid: list[BatchJob] = []
            for j in live:
                if j.done.is_set():
                    continue
                if j.cancelled():
                    j.finish(cancelled_before_generation())
                else:
                    requeue_mid.append(j)
            batch_engine.requeue_background_front(requeue_mid)
            return

        # Filter out any jobs whose client disconnected during Phase 1
        p2_indices: list[int] = []
        for idx, j in enumerate(live):
            if j.cancelled():
                j.finish(cancelled_before_generation())
            else:
                p2_indices.append(idx)
        if not p2_indices:
            return

        p2_jobs = [live[i] for i in p2_indices]
        p2_payloads = [payloads[i] for i in p2_indices]
        p2_prefix_ids = [
            payloads[i]["prompt_ids"] + phase1_ids_list[i] for i in p2_indices
        ]
        p2_thinks = [think_texts[i] for i in p2_indices]

        with prep_lock:
            p2_enc = tokenizer.pad(
                [
                    {"input_ids": seq, "attention_mask": [1] * len(seq)}
                    for seq in p2_prefix_ids
                ],
                padding=True,
                return_tensors="pt",
            ).to("cuda")
        w2 = p2_enc.input_ids.shape[1]
        max_budget = max(p["budget"] for p in p2_payloads)

        def _on_p2_done(sub_i: int, ids: list[int], finish: str, cancelled: bool) -> None:
            pl = p2_payloads[sub_i]
            with prep_lock:
                ans_text = tokenizer.decode(ids, skip_special_tokens=True)
            think_str = p2_thinks[sub_i]
            raw_combined = f"<think>\n{think_str}\n</think>\n{ans_text}" if pl["use_thinking"] else ans_text
            ev = {
                "cancelled": cancelled,
                "role": pl["role"],
                "priority": pl["priority"],
                "lane": lane,
                "used_thinking": pl["use_thinking"],
                "schema_upgraded": pl["schema_upgraded"],
                "think_tokens": len(phase1_ids_list[p2_indices[sub_i]]),
                "answer_tokens": len(ids),
                "output_budget": pl["budget"],
                "peak_allocated_bytes": torch.cuda.max_memory_allocated(),
                "batch_id": batch_id,
                "batch_rows": len(p2_jobs),
                "batch_row": sub_i,
                "batch_seconds": round(time.monotonic() - began, 4),
                "preemptions": p2_jobs[sub_i].preemptions,
            }
            p2_jobs[sub_i].finish(
                {
                    "ans_text": ans_text,
                    "think_str": think_str,
                    "raw_combined": raw_combined,
                    "finish": finish,
                    "cancelled": cancelled,
                    "evidence": ev,
                }
            )

        rows_p2 = BatchRows(
            width=w2,
            eos_token_id=EOS_ID,
            budgets=[p["budget"] for p in p2_payloads],
            cancelled=[j.cancelled for j in p2_jobs],
            completed=_on_p2_done,
        )
        fg_preempt_p2 = ForegroundPreemptCriteria(should_yield)
        grammars = [
            compile_response_grammar(p["effective_schema"]) if p["effective_schema"] is not None else None
            for p in p2_payloads
        ]
        kw2 = dict(
            base_gen_kwargs,
            max_new_tokens=max_budget,
            past_key_values=make_capacity_cache(model.config),
            logits_processor=[BatchGrammar(grammars, rows_p2, model.config.vocab_size)],
            stopping_criteria=StoppingCriteriaList([rows_p2, fg_preempt_p2]),
        )
        with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
            model.generate(**p2_enc, **kw2)
        torch.cuda.synchronize()

        if fg_preempt_p2.preempted:
            requeue_p2: list[BatchJob] = []
            for j in p2_jobs:
                if j.done.is_set():
                    continue
                if j.cancelled():
                    j.finish(cancelled_before_generation())
                else:
                    requeue_p2.append(j)
            batch_engine.requeue_background_front(requeue_p2)
            return

    def run_batch(jobs: list[BatchJob], lane: str) -> None:
        batch_id = uuid.uuid4().hex
        began = time.monotonic()
        rec: dict[str, Any] = {
            "batch_id": batch_id,
            "utc": time.time(),
            "lane": lane,
            "rows": len(jobs),
            "status": "running",
        }
        with log_lock, (args.output / "batches.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        try:
            generate_wave(jobs, batch_id, lane)
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            for j in jobs:
                if not j.requeued_in_last_wave:
                    j.finish(error=RuntimeError(msg))
            rec["error"] = msg
        finally:
            torch.cuda.synchronize()
            rec.update(
                status="failed" if "error" in rec else "completed",
                seconds=round(time.monotonic() - began, 4),
                delivered=sum(j.done.is_set() for j in jobs),
                requeued=sum(j.requeued_in_last_wave for j in jobs),
            )
            with log_lock, (args.output / "batches.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")

    batch_engine = PriorityWaveBatcher(
        run_batch,
        fg_max_rows=args.fg_max_rows,
        bg_max_rows=args.bg_max_rows,
        fg_collect_seconds=args.fg_collect_seconds,
        bg_collect_seconds=args.bg_collect_seconds,
        cancelled_result=cancelled_before_generation,
        worker_context=activity.worker,
    )

    metadata = {
        "model_ids": model_ids,
        "runtime": "bf16/BF16-compute/SDPA-grouped-view/capacity-cache/priority-wave-gateway",
        "precision": "bf16",
        "adapter_merged_in_memory": args.adapter is not None,
        "merged_model_dir": str(args.merged_model) if args.merged_model else None,
        "adapter_sha256": adapter_sha256,
        "thinking_policy": args.thinking_policy,
        "max_think_tokens": args.max_think_tokens,
        "gateway_mode": args.gateway_mode,
        "critic_retries": args.critic_retries,
        "context_config": model.config.max_position_embeddings,
        "grammar": {
            "strict_mode": False,
            "any_order": args.grammar_any_order,
            "mode": "ordered-union" if order_profile is not None else ("any" if args.grammar_any_order else "fixed"),
            "order_profile_sha256": order_profile_sha256,
            "max_whitespace_cnt": args.grammar_max_whitespace_cnt,
        },
        "batching": {
            "enabled": True,
            "fg_max_rows": args.fg_max_rows,
            "bg_max_rows": args.bg_max_rows,
            "fg_collect_seconds": args.fg_collect_seconds,
            "bg_collect_seconds": args.bg_collect_seconds,
            "prefill_chunk_size": 512,
        },
        "activity": activity.metadata(),
        "review_queue_path": str(args.output / "review_queue.jsonl"),
        "started": time.time(),
    }
    gateway_telemetry = GatewayBranchTelemetry()
    review_ledger_path = args.output / "review_queue.jsonl"
    (args.output / "config.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    def _review_queue_count() -> int:
        if not review_ledger_path.exists():
            return 0
        try:
            with review_ledger_path.open("r", encoding="utf-8") as fh:
                return sum(1 for ln in fh if ln.strip())
        except OSError:
            return 0

    class ProdHandler(BaseHTTPRequestHandler):
        def log_message(self, *fmt_args: Any) -> None:
            pass

        def allowed(self) -> bool:
            return is_client_ip_allowed(self.client_address[0], allow_private_lan=not args.loopback_only)

        def send_json(self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionError, OSError):
                pass

        def do_GET(self) -> None:
            if not self.allowed():
                return self.send_json(403, {"error": "Restricted endpoint"})
            if self.path == "/health":
                return self.send_json(200, {"status": "ready"})
            if self.path == "/v1/models":
                return self.send_json(
                    200,
                    {"object": "list", "data": [{"id": name, "object": "model"} for name in model_ids]},
                )
            if self.path == "/qualification/metadata":
                snap_meta = dict(
                    metadata,
                    prefix_cache=prefix_cache.snapshot(),
                    scheduler=dict(batch_engine.stats),
                    gateway_branches=gateway_telemetry.snapshot(),
                    review_queue_entries=_review_queue_count(),
                )
                return self.send_json(200, snap_meta)
            if self.path == "/qualification/activity" and activity.enabled:
                act = activity.snapshot()
                act["scheduler"] = dict(batch_engine.stats)
                act["prefix_cache"] = prefix_cache.snapshot()
                act["gateway_branches"] = gateway_telemetry.snapshot()
                act["review_queue_entries"] = _review_queue_count()
                return self.send_json(200, act)
            self.send_json(404, {"error": "Unknown route"})

        def do_POST(self) -> None:
            with activity.handler() as req_act:
                return self._handle_post(req_act)

        def _execute_single_attempt(
            self,
            payload: dict[str, Any],
            req_act: Any,
            t_start: float,
        ) -> tuple[Any, float]:
            with req_act.waiting():
                if check_socket_disconnected(self.connection):
                    return cancelled_before_generation(), time.monotonic() - t_start
                job = batch_engine.submit(
                    payload,
                    payload["key"],
                    lambda: check_socket_disconnected(self.connection),
                    priority=payload["priority"],
                )
                job.started.wait()
                q_sec = time.monotonic() - t_start
                with req_act.running():
                    res = job.result()
            return res, q_sec

        def _handle_post(self, req_act: Any) -> None:
            if not self.allowed():
                return self.send_json(403, {"error": "Restricted endpoint"})
            if self.path != "/v1/chat/completions":
                return self.send_json(404, {"error": "Unknown route"})

            started = time.monotonic()
            row_log: dict[str, Any] = {"utc": time.time()}
            status = 500
            extra_headers: dict[str, str] = {}
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(content_len).decode("utf-8")
                request = parse_output(raw_body)
                headers_dict = {k.lower(): v for k, v in self.headers.items()}

                payload = prepare_job_payload(request, headers_dict)
                attempt_res, q_sec = self._execute_single_attempt(payload, req_act, started)
                row_log["queue_seconds"] = round(q_sec, 4)

                # Cancelled before/during generation returns a 3-tuple `(resp, ev, 502)`
                if isinstance(attempt_res, tuple):
                    resp_body, ev, status = attempt_res
                    row_log.update(ev)
                    return self.send_json(status, resp_body)

                if attempt_res["cancelled"]:
                    row_log.update(attempt_res["evidence"])
                    return self.send_json(
                        502,
                        {"error": {"type": "client_disconnected", "message": "Client disconnected during generation"}},
                    )

                ev = attempt_res["evidence"]
                val_schema = payload["effective_schema"] if payload["raw_schema"] is None else payload["raw_schema"]
                comp_tokens = ev["think_tokens"] + ev["answer_tokens"]

                if args.gateway_mode == "enabled":
                    def _run_retry(retry_msgs: list[dict[str, Any]]) -> dict[str, Any] | None:
                        if check_socket_disconnected(self.connection):
                            return None
                        retry_payload = prepare_job_payload(
                            request,
                            headers_dict,
                            override_messages=retry_msgs,
                            override_temp=0.0,
                            force_foreground=True,
                        )
                        r_res, _ = self._execute_single_attempt(retry_payload, req_act, time.monotonic())
                        if isinstance(r_res, dict) and not r_res["cancelled"]:
                            return r_res
                        return None

                    outcome = resolve_gateway_turn(
                        role=payload["role"],
                        messages=payload["messages"],
                        effective_schema=payload["effective_schema"],
                        validation_schema=val_schema,
                        attempt1_raw_combined=attempt_res["raw_combined"],
                        attempt1_finish_reason=attempt_res["finish"],
                        max_retries=args.critic_retries,
                        run_retry_fn=_run_retry,
                        telemetry=gateway_telemetry,
                        used_thinking=bool(payload["use_thinking"]),
                        schema_upgraded=bool(payload["schema_upgraded"]),
                        review_ledger_path=review_ledger_path,
                        request_metadata={
                            "server_request_id": req_act.get("request_id") if isinstance(req_act, dict) else None,
                            "headers": dict(headers_dict),
                        },
                    )
                    status, extra_headers, response = build_gateway_http_response(
                        model_name=request["model"],
                        input_tokens=payload["input_count"],
                        completion_tokens=comp_tokens,
                        outcome=outcome,
                    )
                    ev.update(
                        verification_status=outcome["verification_status"],
                        persist_allowed=outcome["persist_allowed"],
                        provisional_review_required=outcome["provisional_review_required"],
                        review_ledger_recorded=bool(outcome.get("review_ledger_recorded", False)),
                        selected_attempt=outcome["selected_attempt"],
                        attempt_count=outcome["attempt_count"],
                        schema_error=outcome["schema_error"],
                        critic_retried=outcome["critic_retried"],
                        confirmed_violations=outcome["confirmed_violations"],
                        uncertain_issues=outcome["uncertain_issues"],
                        repairs_applied=outcome["repairs_applied"],
                        gateway_issues=outcome["gateway_issues"],
                        attempt1_summary=outcome["attempt1_summary"],
                        attempt2_summary=outcome["attempt2_summary"],
                    )
                    if args.archive_response_bodies:
                        ev["final_content"] = outcome["content"]
                        ev["final_reasoning"] = outcome["reasoning_content"]
                else:
                    # Passthrough mode: schema validation only
                    final_content = attempt_res["ans_text"]
                    final_reasoning = attempt_res["think_str"]
                    schema_error = None
                    if val_schema is not None:
                        try:
                            validate_output(val_schema, parse_output(final_content))
                        except ValueError as exc:
                            schema_error = str(exc)
                    if schema_error:
                        status = 502
                        extra_headers = {"X-Spark-Verification-Status": "rejected_schema", "X-Spark-Persist-Allowed": "false"}
                        response = {
                            "error": {
                                "type": "invalid_structured_output",
                                "message": f"Model generation failed schema validation: {schema_error}",
                            }
                        }
                    else:
                        status = 200
                        extra_headers = {"X-Spark-Verification-Status": "passthrough_unverified", "X-Spark-Persist-Allowed": "true"}
                        msg_out: dict[str, Any] = {"role": "assistant", "content": final_content}
                        if final_reasoning:
                            msg_out["reasoning_content"] = final_reasoning
                        response = {
                            "id": "chatcmpl-" + uuid.uuid4().hex,
                            "object": "chat.completion",
                            "created": int(time.time()),
                            "model": request["model"],
                            "choices": [{"index": 0, "finish_reason": attempt_res["finish"], "message": msg_out}],
                            "usage": {
                                "prompt_tokens": payload["input_count"],
                                "completion_tokens": comp_tokens,
                                "total_tokens": payload["input_count"] + comp_tokens,
                            },
                        }
                    ev.update(
                        verification_status="rejected_schema" if schema_error else "passthrough_unverified",
                        persist_allowed=schema_error is None,
                        schema_error=schema_error,
                        critic_retried=False,
                        gateway_issues=[],
                    )
                row_log.update(ev)
            except (ValueError, KeyError, TypeError) as exc:
                status = 400
                response = {"error": {"type": "invalid_request_error", "message": str(exc)}}
                row_log["error"] = str(exc)
            except Exception as exc:
                status = 500
                response = {"error": {"type": "runtime_error", "message": f"{type(exc).__name__}: {exc}"}}
                row_log["error"] = repr(exc)

            row_log.update(status=status, seconds=round(time.monotonic() - started, 4))
            with log_lock, (args.output / "requests.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(row_log) + "\n")
            print(
                json.dumps(
                    {
                        k: row_log.get(k)
                        for k in [
                            "status",
                            "role",
                            "lane",
                            "verification_status",
                            "seconds",
                            "queue_seconds",
                            "critic_retried",
                            "schema_error",
                            "error",
                        ]
                    }
                ),
                flush=True,
            )
            self.send_json(status, response, extra_headers=extra_headers)

    print(json.dumps({"ready": True, "host": args.host, "port": args.port, "models": model_ids}), flush=True)
    server = HighBacklogHTTPServer((args.host, args.port), ProdHandler)
    try:
        server.serve_forever()
    finally:
        batch_engine.close()


if __name__ == "__main__":
    main()
