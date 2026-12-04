"""Hindsight 1.2.1+ Production Writer Gateway & Raw-Response Critic Seam.

Provides four deterministic capabilities at the OpenAI-compatible serving boundary:
  1. Role & Priority Lane classification (`foreground` vs `background`) so live
     user `reflect` calls (`query_rewrite`, `followup_call`, `closing_answer`,
     `structured_final`) preempt background `retain`/`consolidation` waves.
  2. Automatic DeltaOperationList schema hardening: ensures every delta operation
     variant requires its explicit `op` discriminator tag before XGrammar compilation.
  3. Role-gated `<think>` policy: enables bounded micro-reasoning on the 6 symbolic
     roles while keeping deterministic fast roles at 0 thinking overhead, stripping
     `<think>...</think>` cleanly into `reasoning_content`.
  4. Raw-response deterministic repair (`native_postcheck` + `retain_guard`) and
     contract/fidelity verification with 1-shot targeted Critic Retry builders.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import sys
from typing import Any

QUAL_DIR = Path(__file__).resolve().parents[1]
PROD_DIR = Path(__file__).resolve().parent
for p in (str(QUAL_DIR), str(PROD_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from hindsight_verifiers import _clean_hindsight_unit_text, runtime_critic_check
from reasoning_traces import THINKING_ROLES as ROLE_GATED_THINKING_ROLES

FOREGROUND_ROLES = frozenset({
    "connection_probe",
    "query_rewrite",
    "followup_call",
    "reflect_tool_call",
    "closing_answer",
    "structured_final",
    "length_rewrite",
    "initial_page",
    "generic_json_edit",
})

BACKGROUND_ROLES = frozenset({
    "retain",
    "consolidation",
    "dedup",
    "page_update",
    "retraction",
})

_ANCHOR_RE = re.compile(
    r"(?:Event Date|Reference Date|Anchor|Current Time|Timestamp)\s*:[^\n]*?"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2}))",
    re.I,
)
_STRUCTURED_DOC_RE = re.compile(r'(\{\s*"version"\s*:\s*2\s*,\s*"sections"\s*:\s*\[.*?\n\})', re.S)

HARDENED_DELTA_OPERATION_SCHEMA: dict[str, Any] = {
    "$defs": {
        "AddSectionOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "add_section", "type": "string"},
                "heading": {"type": "string"},
                "level": {"type": "integer"},
                "blocks": {"items": {"type": "string"}, "type": "array"},
                "after_section_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "new_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            },
            "required": ["op", "heading"],
            "title": "AddSectionOp",
            "type": "object",
        },
        "AppendBlockOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "append_block", "type": "string"},
                "section_id": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["op", "section_id", "text"],
            "title": "AppendBlockOp",
            "type": "object",
        },
        "InsertBlockOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "insert_block", "type": "string"},
                "section_id": {"type": "string"},
                "after_block_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "text": {"type": "string"},
            },
            "required": ["op", "section_id", "text"],
            "title": "InsertBlockOp",
            "type": "object",
        },
        "RemoveBlockOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "remove_block", "type": "string"},
                "section_id": {"type": "string"},
                "block_id": {"type": "string"},
            },
            "required": ["op", "section_id", "block_id"],
            "title": "RemoveBlockOp",
            "type": "object",
        },
        "RemoveSectionOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "remove_section", "type": "string"},
                "section_id": {"type": "string"},
            },
            "required": ["op", "section_id"],
            "title": "RemoveSectionOp",
            "type": "object",
        },
        "RenameSectionOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "rename_section", "type": "string"},
                "section_id": {"type": "string"},
                "new_heading": {"type": "string"},
            },
            "required": ["op", "section_id", "new_heading"],
            "title": "RenameSectionOp",
            "type": "object",
        },
        "ReplaceBlockOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "replace_block", "type": "string"},
                "section_id": {"type": "string"},
                "block_id": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["op", "section_id", "block_id", "text"],
            "title": "ReplaceBlockOp",
            "type": "object",
        },
        "ReplaceSectionBlocksOp": {
            "additionalProperties": False,
            "properties": {
                "op": {"const": "replace_section_blocks", "type": "string"},
                "section_id": {"type": "string"},
                "blocks": {"items": {"type": "string"}, "type": "array"},
            },
            "required": ["op", "section_id"],
            "title": "ReplaceSectionBlocksOp",
            "type": "object",
        },
    },
    "additionalProperties": False,
    "properties": {
        "operations": {
            "items": {
                "anyOf": [
                    {"$ref": "#/$defs/AppendBlockOp"},
                    {"$ref": "#/$defs/InsertBlockOp"},
                    {"$ref": "#/$defs/ReplaceBlockOp"},
                    {"$ref": "#/$defs/RemoveBlockOp"},
                    {"$ref": "#/$defs/AddSectionOp"},
                    {"$ref": "#/$defs/RemoveSectionOp"},
                    {"$ref": "#/$defs/ReplaceSectionBlocksOp"},
                    {"$ref": "#/$defs/RenameSectionOp"},
                ]
            },
            "title": "Operations",
            "type": "array",
        }
    },
    "required": ["operations"],
    "title": "DeltaOperationList",
    "type": "object",
}


def infer_hindsight_role(
    messages: list[dict[str, Any]],
    response_schema: dict[str, Any] | None,
    headers: dict[str, str] | None = None,
) -> str:
    """Deterministically infer the Hindsight main-LLM role from schema & messages."""
    if headers:
        lowered = {k.lower(): v.strip() for k, v in headers.items()}
        explicit = lowered.get("x-hindsight-role")
        if explicit:
            return explicit

    combined = "\n".join(str(m.get("content", "")) for m in messages)
    low = combined.casefold()
    has_system = any(m.get("role") == "system" for m in messages)

    if response_schema is None or response_schema == {"type": "object"}:
        if response_schema is None:
            # Stock Hindsight 1.2.1 sends `mental_model_retraction_ops` in text mode
            # (omitting `response_format=DeltaOperationList`) while expecting DeltaOperationList JSON.
            if (
                "removing *retracted information*" in low
                or "## retracted facts" in low
                or ("## still-supported facts" in low and "matching the operations schema" in low)
            ):
                return "retraction"
            if (
                ("surgical delta update" in low or "integrating *new information*" in low)
                and "matching the operations schema" in low
            ):
                return "page_update"
            if (
                "target budget:" in low
                or "document to shorten:" in low
                or "text to rewrite:" in low
                or "fits within the requested token budget" in low
            ):
                return "length_rewrite"
            if "search query" in low or "search queries" in low or "12 words" in low:
                return "query_rewrite"
            if len(messages) == 1 and low.strip() in {"say 'ok'", 'say "ok"', "say ok"}:
                return "connection_probe"
            return "length_rewrite"
        return "generic_json_edit"

    props = response_schema.get("properties", {}) if isinstance(response_schema, dict) else {}
    prop_names = set(props.keys())

    if "call" in prop_names and len(prop_names) <= 2:
        return "reflect_tool_call"
    if "facts" in prop_names and "deletes" in prop_names:
        return "consolidation"
    if "facts" in prop_names:
        return "retain"
    if "operations" in prop_names:
        if "retracted" in low or "still-supported" in low or "withdraw" in low:
            return "retraction"
        return "page_update"
    if "query" in prop_names and ("max_tokens" in prop_names or "reason" in prop_names):
        return "followup_call"
    if "action" in prop_names and "text" in prop_names and len(prop_names) <= 4:
        return "dedup"
    if "markdown" in prop_names and "answer_found" in prop_names:
        return "initial_page"
    if "answer" in prop_names and "answer_found" in prop_names:
        return "closing_answer"
    if not has_system:
        return "generic_json_edit"
    return "structured_final"


def classify_request_priority(role: str, headers: dict[str, str] | None = None) -> str:
    """Return 'foreground' or 'background' lane for the PriorityWaveBatcher."""
    if headers:
        lowered = {k.lower(): v.strip().lower() for k, v in headers.items()}
        lane = lowered.get("x-hindsight-lane") or lowered.get("x-priority")
        if lane in ("foreground", "high", "0", "urgent"):
            return "foreground"
        if lane in ("background", "low", "1", "batch"):
            return "background"
    if role in BACKGROUND_ROLES:
        return "background"
    return "foreground"


def should_enable_thinking(
    role: str,
    thinking_policy: str = "role_gated",
    explicit_enable: bool | None = None,
) -> bool:
    """Determine whether Phase-1 `<think>...</think>` micro-reasoning is active."""
    if explicit_enable is not None:
        return bool(explicit_enable)
    if thinking_policy == "always":
        return True
    if thinking_policy == "never":
        return False
    return role in ROLE_GATED_THINKING_ROLES


def upgrade_delta_schema_if_needed(
    schema: dict[str, Any] | None,
    role: str | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Ensure every DeltaOperationList item variant explicitly requires `'op'`, and supply
    `HARDENED_DELTA_OPERATION_SCHEMA` when stock Hindsight sends text-mode delta/retraction calls."""
    if schema is None and role in ("retraction", "page_update"):
        return deepcopy(HARDENED_DELTA_OPERATION_SCHEMA), True
    if not isinstance(schema, dict):
        return schema, False

    upgraded = deepcopy(schema)
    changed = False

    def _visit(node: Any) -> None:
        nonlocal changed
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict) and "op" in props:
                op_prop = props["op"]
                if isinstance(op_prop, dict) and ("const" in op_prop or "enum" in op_prop):
                    req = list(node.get("required", []))
                    if "op" not in req:
                        node["required"] = ["op"] + req
                        changed = True
                    if "additionalProperties" not in node:
                        node["additionalProperties"] = False
                        changed = True
            for v in node.values():
                _visit(v)
        elif isinstance(node, list):
            for item in node:
                _visit(item)

    if "operations" in upgraded.get("properties", {}) or "$defs" in upgraded:
        _visit(upgraded)
    ef_def = upgraded.get("$defs", {}).get("ExtractedFact")
    if isinstance(ef_def, dict) and isinstance(ef_def.get("properties"), dict):
        all_ef_keys = list(ef_def["properties"].keys())
        if ef_def.get("required") != all_ef_keys:
            ef_def["required"] = all_ef_keys
            changed = True
    return (upgraded if changed else schema), changed


def extract_prompt_context(role: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Best-effort extraction of structured document or retain source/anchor from native prompts."""
    user_text = messages[-1].get("content", "") if messages else ""
    ctx: dict[str, Any] = {"document": None, "source_chunk": None, "event_date": None}

    if role in ("retraction", "page_update"):
        # Search JSON code blocks or inline structured document objects
        for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", user_text, flags=re.S):
            try:
                cand = json.loads(m.group(1))
                if isinstance(cand, dict) and isinstance(cand.get("sections"), list):
                    ctx["document"] = cand
                    break
            except ValueError:
                pass
        if ctx["document"] is None:
            m_doc = _STRUCTURED_DOC_RE.search(user_text)
            if m_doc:
                try:
                    cand = json.loads(m_doc.group(1))
                    if isinstance(cand, dict) and isinstance(cand.get("sections"), list):
                        ctx["document"] = cand
                except ValueError:
                    pass

    elif role == "retain":
        m_anc = _ANCHOR_RE.search(user_text)
        if m_anc:
            ctx["event_date"] = m_anc.group(1)
        for marker in ("\nContent:\n", "Content:\n", "Text to extract facts from:", "INPUT TEXT:", "Source:", "Chunk:"):
            if marker in user_text:
                ctx["source_chunk"] = user_text.split(marker, 1)[1].strip()
                break
    return ctx


def postprocess_and_verify(
    role: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    raw_output: str,
) -> dict[str, Any]:
    """Run deterministic postcheck, retain_guard repair, and two-tier critic check on raw model output."""
    ctx = extract_prompt_context(role, messages)
    res = runtime_critic_check(
        role=role,
        messages=messages,
        response_schema=schema,
        raw_output=raw_output,
        document=ctx["document"],
        source_chunk=ctx["source_chunk"],
        event_date=ctx["event_date"],
    )
    return {
        "ok": res["ok"],
        "verification_status": res["verification_status"],
        "content": res["repaired_answer"],
        "reasoning_content": res["thinking"],
        "confirmed_violations": res["confirmed_violations"],
        "uncertain_issues": res["uncertain_issues"],
        "repairs_applied": res["repairs_applied"],
        "issues": res["issues"],
        "critic_feedback": res["critic_feedback"],
    }


def build_critic_retry_messages(
    messages: list[dict[str, Any]],
    failed_content: str,
    critic_feedback: str,
) -> list[dict[str, Any]]:
    """Construct a 1-shot targeted Critic Retry message list.

    Appends the critic instruction directly onto the final `user` turn rather than
    injecting an out-of-distribution 4-turn `[system, user, assistant, user]` history
    containing `failed_content` (which under greedy decoding biases 4B models to copy
    their flawed Attempt-1 phrasing). Verification on Attempt 2 still runs against
    the untouched original `messages`.
    """
    _ = failed_content
    retry_msgs = deepcopy(messages)
    directive = (
        f"\n\n[VERIFICATION CRITIC — MANDATORY CORRECTION]\n"
        f"{critic_feedback}\n"
        "Do NOT copy any clock time from an earlier date or another observation onto a date-only fact. "
        "Emit ONLY the corrected final response adhering strictly to all source facts and schema constraints."
    )
    for idx in range(len(retry_msgs) - 1, -1, -1):
        if retry_msgs[idx].get("role") == "user" and isinstance(retry_msgs[idx].get("content"), str):
            retry_msgs[idx]["content"] = retry_msgs[idx]["content"] + directive
            return retry_msgs
    retry_msgs.append({"role": "user", "content": directive.lstrip()})
    return retry_msgs


MAX_CRITIC_RETRIES = 1

IMPLEMENTED_GATEWAY_BRANCHES = (
    "thinking_phase1",
    "delta_schema_upgrade",
    "proper_noun_typo_repair",
    "native_postcheck_delta_repair",
    "followup_broaden_query_repair",
    "retain_guard_fact_repair",
    "retain_dedup_duplicate_facts",
    "consolidation_clear_unrelated_obs_text",
    "critic_retry_triggered",
    "critic_retry_resolved_passed_checks",
    "uncertain_review_non_destructive",
    "confirmed_violation_http422_refusal",
    "schema_error_http502_refusal",
    "durable_review_ledger_recorded",
)

import argparse as _argparse
from contextlib import contextmanager as _contextmanager
import datetime as _dt
import hashlib as _hashlib
import os as _os
import threading as _threading
import time as _time
import uuid as _uuid

from hindsight_verifiers import apply_delta_operations_strict, strict_json_loads

_REVIEW_LEDGER_LOCK = _threading.Lock()

VALID_REVIEW_RESOLUTION_ACTIONS = frozenset({
    "approved_as_persisted",
    "amended_downstream",
    "rolled_back_downstream",
    "acknowledged_refusal",
})

NON_TERMINAL_REVIEW_PROGRESS_ACTIONS = frozenset({
    "applying_amendment",
})

ALL_REVIEW_LEDGER_ACTIONS = VALID_REVIEW_RESOLUTION_ACTIONS | NON_TERMINAL_REVIEW_PROGRESS_ACTIONS


def _canonical_json_sha256(obj: Any) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _hashlib.sha256(blob).hexdigest()


@_contextmanager
def _interprocess_ledger_lock(ledger_path: Path):
    """Acquire both intra-process thread lock and OS-level inter-process file lock for `ledger_path`."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = ledger_path.parent / f".{ledger_path.name}.lock"
    with _REVIEW_LEDGER_LOCK:
        fd = _os.open(str(lock_file), _os.O_CREAT | _os.O_RDWR, 0o600)
        try:
            if _os.name == "nt":
                import msvcrt as _msvcrt

                _os.lseek(fd, 0, _os.SEEK_SET)
                while True:
                    try:
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        _time.sleep(0.005)
                try:
                    yield
                finally:
                    try:
                        _os.lseek(fd, 0, _os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl as _fcntl

                _fcntl.flock(fd, _fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                _os.close(fd)
            except OSError:
                pass


def _extract_correlation_metadata(
    role: str,
    messages: list[dict[str, Any]],
    ctx: dict[str, Any],
    outcome: dict[str, Any],
    request_metadata: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]]]:
    """Build deterministic downstream correlation metadata + reconstructed post-delta document / retain facts."""
    meta = dict(request_metadata or {})
    raw_headers = meta.get("headers") if isinstance(meta.get("headers"), dict) else {}
    low_headers = {str(k).lower(): str(v).strip() for k, v in raw_headers.items() if v is not None}

    def _pick(*keys: str) -> str | None:
        for k in keys:
            val = meta.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()
            hval = low_headers.get(k.lower())
            if hval:
                return hval
        return None

    user_text = str(messages[-1].get("content", "")) if messages else ""
    m_topic = re.search(r"##\s*Topic[^\n]*\n\s*([^\n#]+)", user_text, flags=re.I)
    topic_name = m_topic.group(1).strip() if m_topic else None

    doc = ctx.get("document") if isinstance(ctx.get("document"), dict) else None
    post_delta_doc: dict[str, Any] | None = None
    if role in ("page_update", "retraction") and doc is not None and isinstance(outcome.get("content"), str):
        try:
            parsed_ops = strict_json_loads(outcome["content"])
            if isinstance(parsed_ops, dict) and isinstance(parsed_ops.get("operations"), list):
                cand_doc, errs = apply_delta_operations_strict(doc, parsed_ops["operations"])
                if cand_doc is not None and not errs:
                    post_delta_doc = cand_doc
        except ValueError:
            pass

    extracted_facts: list[dict[str, Any]] = []
    if role == "retain" and isinstance(outcome.get("content"), str):
        try:
            parsed_ret = strict_json_loads(outcome["content"])
            if isinstance(parsed_ret, dict) and isinstance(parsed_ret.get("facts"), list):
                for f in parsed_ret["facts"]:
                    if isinstance(f, dict):
                        extracted_facts.append({
                            "what": f.get("what"),
                            "who": f.get("who"),
                            "when": f.get("when"),
                            "where": f.get("where"),
                            "fact_kind": f.get("fact_kind"),
                            "occurred_start": f.get("occurred_start"),
                        })
        except ValueError:
            pass

    section_ids = [
        str(s.get("id")) for s in (doc.get("sections", []) if doc else [])
        if isinstance(s, dict) and s.get("id") is not None
    ]
    block_ids = [
        str(b.get("id"))
        for s in (doc.get("sections", []) if doc else [])
        if isinstance(s, dict)
        for b in (s.get("blocks", []) if isinstance(s.get("blocks"), list) else [])
        if isinstance(b, dict) and b.get("id") is not None
    ]
    first_heading = next(
        (str(s.get("heading")).strip() for s in (doc.get("sections", []) if doc else []) if isinstance(s, dict) and s.get("heading")),
        None,
    )

    source_chunk = ctx.get("source_chunk")
    correlation = {
        "request_id": _pick("request_id", "server_request_id", "x-request-id"),
        "bank_id": _pick("bank_id", "x-bank-id", "x-hindsight-bank-id"),
        "document_id": _pick("document_id", "x-document-id", "x-hindsight-document-id") or (str(doc["id"]) if doc and doc.get("id") else None),
        "mental_model_id": _pick("mental_model_id", "x-mental-model-id", "x-hindsight-mental-model-id"),
        "operation_id": _pick("operation_id", "x-operation-id", "x-hindsight-operation-id"),
        "topic_name": topic_name,
        "first_section_heading": first_heading,
        "section_ids": section_ids,
        "block_ids": block_ids,
        "prior_document_sha256": _canonical_json_sha256(doc) if doc is not None else None,
        "post_delta_document_sha256": _canonical_json_sha256(post_delta_doc) if post_delta_doc is not None else None,
        "source_chunk_sha256": _hashlib.sha256(source_chunk.encode("utf-8")).hexdigest() if isinstance(source_chunk, str) and source_chunk else None,
    }
    return correlation, post_delta_doc, extracted_facts


def _ledger_durability_mode() -> str:
    """Return platform-accurate durability mode without overclaiming host-power-loss guarantees (`V3-SP5`)."""
    if _os.name != "nt":
        return "os_fsync_file_and_parent_dir"
    return "os_fsync_file_windows_replace_no_dir_fsync"


def _fsync_parent_directory(parent: Path) -> bool:
    """On POSIX/Linux, `fsync` the parent directory FD after `os.replace` so the directory entry is flushed (`V3-SP5`).

    Propagates `OSError` to the caller so `resolve_gateway_turn` fails closed (`HTTP 503`) if directory sync fails.
    Note: OS-level `fsync` does not prove hardware power-loss survival against storage controllers that ignore cache flush.
    """
    if _os.name == "nt":
        return False
    flags = _os.O_RDONLY | getattr(_os, "O_DIRECTORY", 0)
    dir_fd = _os.open(str(parent), flags)
    try:
        _os.fsync(dir_fd)
    finally:
        try:
            _os.close(dir_fd)
        except OSError:
            pass
    return True


def _atomic_append_fsync_line(
    p: Path,
    line_or_builder: str | Any,
) -> dict[str, Any] | None:
    """Append a JSONL line to `p` via state-validated CAS copy-on-write + `os.fsync` + `os.replace` + POSIX dir `fsync`.

    Guarantees (`V2-SP4`, `V3-SP3`, `V3-SP5`):
      - `os.fsync` on the private `.tmp` file executes OUTSIDE `_interprocess_ledger_lock`, so a stalled
        or failing `fsync` in one process NEVER blocks another writer and NEVER truncates or erases bytes
        committed by a concurrent process.
      - When `line_or_builder` is a callable `(prior_bytes: bytes) -> tuple[str | None, dict[str, Any]]`,
        it is re-evaluated on every CAS retry against the latest committed ledger bytes AND verified inside
        `_interprocess_ledger_lock` immediately before `os.replace`, preventing stale state transitions
        (such as an older `approved_as_persisted` overwriting a newer `applying_amendment`).
      - On POSIX/Linux (`_os.name != "nt"`), `os.replace(tmp_path, p)` is immediately followed by
        `_fsync_parent_directory(p.parent)` before returning acknowledgement to the caller.
    """
    p.parent.mkdir(parents=True, exist_ok=True)
    is_builder = callable(line_or_builder)
    for _ in range(128):
        with _interprocess_ledger_lock(p):
            prior_bytes = p.read_bytes() if p.exists() else b""

        built_record: dict[str, Any] | None = None
        if is_builder:
            built_line, built_record = line_or_builder(prior_bytes)
            if built_line is None:
                _fsync_parent_directory(p.parent)
                return built_record
            payload = built_line.encode("utf-8")
        else:
            payload = str(line_or_builder).encode("utf-8")

        prefix = b"\n" if (prior_bytes and not prior_bytes.endswith(b"\n")) else b""
        staged_bytes = prior_bytes + prefix + payload
        tmp_path = p.parent / f".{p.name}.{_os.getpid()}.{_uuid.uuid4().hex}.tmp"
        try:
            with tmp_path.open("wb") as tf:
                tf.write(staged_bytes)
                tf.flush()
                _os.fsync(tf.fileno())
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        replaced_ok = False
        with _interprocess_ledger_lock(p):
            cur_bytes = p.read_bytes() if p.exists() else b""
            if cur_bytes != prior_bytes:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            try:
                _os.replace(tmp_path, p)
                replaced_ok = True
            except OSError:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        if replaced_ok:
            _fsync_parent_directory(p.parent)
            return built_record
    raise OSError(f"Exceeded CAS retry budget appending to review ledger {p}")


def append_durable_review_ledger(
    ledger_path: Path | str,
    *,
    role: str,
    messages: list[dict[str, Any]],
    outcome: dict[str, Any],
    attempt1_proposed_content: str | None,
    attempt2_proposed_content: str | None,
    request_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Durably append (`flush` + `os.fsync` + POSIX parent-dir `os.fsync`) a non-verified gateway turn to `review_queue.jsonl`.

    Acknowledgement & durability boundary:
      - Stock Hindsight 1.2.1's `OpenAICompatibleLLM.call()` parses only `choices[0].message.content`,
        `finish_reason`, and `usage`, discarding custom JSON fields and HTTP headers.
      - Every non-verified turn (`uncertain_review`, `rejected_confirmed_violation`, `rejected_schema`)
        is serialized with full reconstruction context (`messages`, `prior_document`, `post_delta_document`,
        `source_chunk`, `correlation`, `entry_sha256`) and flushed + `os.fsync()`ed (including parent
        directory `os.fsync()` on POSIX/Linux) BEFORE `review_ledger_recorded=True` or HTTP 200 provisional
        persistence is returned. Process-level fault tests verify syscall ordering and CAS concurrency, not
        physical host power-loss media behavior.
      - Any `OSError` during directory creation, write, flush, replace, or `os.fsync` propagates to the caller so
        `resolve_gateway_turn` fails closed (`HTTP 503`, `persist_allowed=False`) rather than silently
        permitting unlogged provisional writes.
    """
    p = Path(ledger_path)
    prompt_sha256 = _canonical_json_sha256(messages)
    ctx = extract_prompt_context(role, messages)
    doc = ctx.get("document") if isinstance(ctx.get("document"), dict) else None
    doc_blocks = (
        sum(len(s.get("blocks", [])) for s in doc.get("sections", []) if isinstance(s, dict))
        if doc is not None
        else None
    )
    correlation, post_delta_doc, extracted_facts = _extract_correlation_metadata(
        role, messages, ctx, outcome, request_metadata
    )
    review_state = "pending_review" if outcome.get("persist_allowed") else "refused_not_persisted"
    record_body: dict[str, Any] = {
        "record_type": "review_entry",
        "record_id": f"rev-{_uuid.uuid4().hex[:16]}",
        "review_state": review_state,
        "ledger_version": 1,
        "durability_mode": _ledger_durability_mode(),
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "role": role,
        "verification_status": outcome.get("verification_status"),
        "http_status": outcome.get("http_status"),
        "persist_allowed": outcome.get("persist_allowed"),
        "provisional_review_required": outcome.get("provisional_review_required"),
        "attempt_count": outcome.get("attempt_count"),
        "selected_attempt": outcome.get("selected_attempt"),
        "critic_retried": outcome.get("critic_retried"),
        "prompt_sha256": prompt_sha256,
        "correlation": correlation,
        "source_context": {
            "document_block_count": doc_blocks,
            "event_date": ctx.get("event_date"),
            "has_source_chunk": bool(ctx.get("source_chunk")),
        },
        "reconstruction_context": {
            "messages": deepcopy(messages),
            "prior_document": deepcopy(doc),
            "post_delta_document": post_delta_doc,
            "source_chunk": ctx.get("source_chunk"),
            "event_date": ctx.get("event_date"),
            "extracted_fact_summaries": extracted_facts,
        },
        "confirmed_violations": list(outcome.get("confirmed_violations", [])),
        "uncertain_issues": list(outcome.get("uncertain_issues", [])),
        "repairs_applied": list(outcome.get("repairs_applied", [])),
        "schema_error": outcome.get("schema_error"),
        "attempt1_proposed_content": attempt1_proposed_content,
        "attempt2_proposed_content": attempt2_proposed_content,
        "selected_content": outcome.get("content"),
    }
    record = {**record_body, "entry_sha256": _canonical_json_sha256(record_body)}
    line = json.dumps(record, ensure_ascii=False) + "\n"
    _atomic_append_fsync_line(p, line)
    return record


def _is_legal_ledger_state_step(cur_state: str, next_state: str) -> bool:
    if cur_state == "pending_review":
        return next_state in ("approved_as_persisted", "applying_amendment")
    if cur_state == "applying_amendment":
        return next_state in ("applying_amendment", "amended_downstream", "rolled_back_downstream")
    if cur_state == "refused_not_persisted":
        return next_state == "acknowledged_refusal"
    return False


def _load_ledger_state_from_bytes(raw_bytes: bytes) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    corrupt_lines: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        txt = raw_line.decode("utf-8", errors="replace").strip()
        if not txt:
            continue
        try:
            obj = json.loads(txt)
            if not isinstance(obj, dict):
                raise ValueError("ledger row is not a JSON object")
        except ValueError as exc:
            corrupt_lines.append({"line_number": line_no, "reason": f"json_parse_error:{exc}", "raw_prefix": txt[:120]})
            continue

        expected_sha = obj.get("entry_sha256")
        if expected_sha is not None:
            body_without_sha = {k: v for k, v in obj.items() if k != "entry_sha256"}
            actual_sha = _canonical_json_sha256(body_without_sha)
            if actual_sha != expected_sha:
                corrupt_lines.append({
                    "line_number": line_no,
                    "reason": f"entry_sha256_mismatch:{actual_sha}!={expected_sha}",
                    "record_id": obj.get("record_id"),
                })
                continue

        rtype = obj.get("record_type", "review_entry")
        rid = str(obj.get("record_id") or f"legacy-line-{line_no}")
        if rtype == "review_entry":
            entries[rid] = {
                **obj,
                "record_id": rid,
                "ledger_version": int(obj.get("ledger_version") or 1),
                "active_amendment_id": None,
                "active_amendment_targets": [],
                "progress_history": [],
                "resolution": None,
            }
        elif rtype in ("review_progress", "review_resolution"):
            target_id = str(obj.get("record_id", ""))
            if target_id in entries:
                ent = entries[target_id]
                cur_st = str(ent.get("review_state", ""))
                rstate = str(obj.get("review_state", ""))
                if not _is_legal_ledger_state_step(cur_st, rstate):
                    corrupt_lines.append({
                        "line_number": line_no,
                        "reason": f"illegal_ledger_state_transition:{cur_st}->{rstate}",
                        "record_id": target_id,
                    })
                    continue
                ent["review_state"] = rstate
                ent["ledger_version"] = int(ent.get("ledger_version", 1)) + 1
                if rstate in NON_TERMINAL_REVIEW_PROGRESS_ACTIONS:
                    if obj.get("amendment_id"):
                        ent["active_amendment_id"] = str(obj["amendment_id"])
                    if isinstance(obj.get("downstream_target_ids"), list) and obj["downstream_target_ids"]:
                        ent["active_amendment_targets"] = [str(x) for x in obj["downstream_target_ids"] if str(x).strip()]
                    ent.setdefault("progress_history", []).append(obj)
                else:
                    ent["resolution"] = obj
            else:
                corrupt_lines.append({
                    "line_number": line_no,
                    "reason": f"orphan_resolution_for_unknown_record:{target_id}",
                })

    pending = [
        e for e in entries.values()
        if e.get("review_state") in ("pending_review", *NON_TERMINAL_REVIEW_PROGRESS_ACTIONS)
    ]
    applying = [e for e in entries.values() if e.get("review_state") in NON_TERMINAL_REVIEW_PROGRESS_ACTIONS]
    resolved = [e for e in entries.values() if e.get("review_state") in VALID_REVIEW_RESOLUTION_ACTIONS]
    refused = [e for e in entries.values() if e.get("review_state") == "refused_not_persisted"]
    return {
        "entries": entries,
        "pending_review": pending,
        "applying_amendment": applying,
        "resolved": resolved,
        "refused": refused,
        "corrupt_lines": corrupt_lines,
    }


def load_review_ledger_state(ledger_path: Path | str) -> dict[str, Any]:
    """Load `review_queue.jsonl`, verify `entry_sha256` & legal transitions, tolerate torn crash lines, and fold resolutions."""
    p = Path(ledger_path)
    if not p.exists():
        return _load_ledger_state_from_bytes(b"")
    return _load_ledger_state_from_bytes(p.read_bytes())


def locate_downstream_records_for_entry(
    entry: dict[str, Any],
    *,
    mental_models: list[dict[str, Any]] | None = None,
    memory_units: list[dict[str, Any]] | None = None,
    bank_scope: str | None = None,
    mental_model_scope: str | None = None,
    document_scope: str | None = None,
) -> dict[str, Any]:
    """Deterministically correlate a ledger entry to downstream Hindsight PostgreSQL rows
    (`mental_models` or `memory_units`) without conflating duplicate/cross-bank/stale/unprojected rows.

    Correlation safety guarantees (`V2-SP6`, `V3-SP3/SP4`):
      - Explicit `mental_model_id` (or `mental_model_scope`) strictly constrains candidates;
        content hashes are NEVER ORed to include a different `mental_model_id`.
      - When `eff_bank` is present on the ledger entry/scope, candidate rows missing `bank_id` are
        refused as `ambiguous_*_candidates` (`candidate_missing_bank_id_projection`) rather than
        assumed to belong to `eff_bank`.
      - When `post_delta_document_sha256` or `prior_document_sha256` is recorded on the ledger entry,
        candidate `mental_models` rows missing `structured_content` are refused as
        `candidate_missing_structured_content_projection` rather than blindly matched by ID alone.
      - Pages modified after `post_delta_document_sha256` are surfaced in `stale_or_diverged_candidates`
        with `remediation_ready=False` rather than blindly overwritten.
    """
    corr = entry.get("correlation") or {}
    recon = entry.get("reconstruction_context") or {}
    role = entry.get("role")
    matched_mm: list[dict[str, Any]] = []
    ambiguous_mm: list[dict[str, Any]] = []
    stale_mm: list[dict[str, Any]] = []
    matched_mem: list[dict[str, Any]] = []
    ambiguous_mem: list[dict[str, Any]] = []
    ambiguity_reason: str | None = None

    post_sha = corr.get("post_delta_document_sha256")
    prior_sha = corr.get("prior_document_sha256")
    eff_bank = str(corr.get("bank_id") or bank_scope or "").strip() or None
    eff_mm_id = str(corr.get("mental_model_id") or mental_model_scope or "").strip() or None
    eff_doc_id = str(corr.get("document_id") or document_scope or "").strip() or None
    topic_name = str(corr.get("topic_name") or "").strip().casefold() or None

    parsed_mms: list[dict[str, Any]] = []
    missing_bank_mms: list[dict[str, Any]] = []
    for mm in mental_models or []:
        raw_bank = mm.get("bank_id")
        row_bank = str(raw_bank).strip() if (raw_bank is not None and str(raw_bank).strip()) else None
        mm_id = str(mm.get("id") or mm.get("mental_model_id") or "").strip()
        sc = mm.get("structured_content")
        if isinstance(sc, str):
            try:
                sc = json.loads(sc)
            except ValueError:
                sc = None
        sc_sha = _canonical_json_sha256(sc) if isinstance(sc, dict) else None
        row_name = str(mm.get("name") or "").strip()
        row_obj = {
            "id": mm_id,
            "bank_id": row_bank,
            "name": row_name or None,
            "structured_content_sha256": sc_sha,
        }
        if eff_bank and row_bank is None:
            missing_bank_mms.append(row_obj)
            continue
        if eff_bank and row_bank != eff_bank:
            continue
        parsed_mms.append(row_obj)

    if eff_mm_id:
        id_hits = [r for r in parsed_mms if r["id"] == eff_mm_id]
        unprojected_bank_id_hits = [r for r in missing_bank_mms if r["id"] == eff_mm_id]
        distinct_banks = {r["bank_id"] for r in id_hits}
        if unprojected_bank_id_hits and not id_hits:
            ambiguity_reason = "candidate_missing_bank_id_projection"
            ambiguous_mm.extend({**r, "matched_by": ["mental_model_id"]} for r in unprojected_bank_id_hits)
        elif len(id_hits) > 1 or (eff_bank is None and len(distinct_banks) > 1) or (id_hits and unprojected_bank_id_hits):
            ambiguity_reason = "explicit_mental_model_id_ambiguous_across_banks"
            ambiguous_mm.extend({**r, "matched_by": ["mental_model_id"]} for r in (id_hits + unprojected_bank_id_hits))
        elif len(id_hits) == 1:
            hit = id_hits[0]
            reasons = ["mental_model_id"]
            if (post_sha or prior_sha) and hit["structured_content_sha256"] is None:
                ambiguity_reason = "candidate_missing_structured_content_projection"
                ambiguous_mm.append({**hit, "matched_by": ["mental_model_id"]})
            elif post_sha and hit["structured_content_sha256"] == post_sha:
                reasons.append("post_delta_document_sha256")
                matched_mm.append({"id": hit["id"], "bank_id": hit["bank_id"], "matched_by": reasons})
            elif post_sha is None and prior_sha and hit["structured_content_sha256"] == prior_sha:
                reasons.append("prior_document_sha256")
                matched_mm.append({"id": hit["id"], "bank_id": hit["bank_id"], "matched_by": reasons})
            elif post_sha and hit["structured_content_sha256"] is not None and hit["structured_content_sha256"] != post_sha:
                ambiguity_reason = "downstream_page_diverged_from_post_delta_sha256"
                stale_mm.append({
                    **hit,
                    "expected_post_delta_sha256": post_sha,
                    "prior_document_sha256": prior_sha,
                    "matched_by": ["mental_model_id"],
                })
            elif prior_sha and hit["structured_content_sha256"] is not None and hit["structured_content_sha256"] != prior_sha:
                ambiguity_reason = "downstream_page_diverged_from_prior_sha256"
                stale_mm.append({
                    **hit,
                    "expected_prior_sha256": prior_sha,
                    "matched_by": ["mental_model_id"],
                })
            else:
                matched_mm.append({"id": hit["id"], "bank_id": hit["bank_id"], "matched_by": reasons})
    elif post_sha or prior_sha:
        target_sha = post_sha or prior_sha
        sha_label = "post_delta_document_sha256" if post_sha else "prior_document_sha256"
        sha_hits = [r for r in parsed_mms if r["structured_content_sha256"] == target_sha]
        unprojected_sha_hits = [r for r in missing_bank_mms if r["structured_content_sha256"] == target_sha]
        if unprojected_sha_hits:
            ambiguity_reason = "candidate_missing_bank_id_projection"
            ambiguous_mm.extend({**r, "matched_by": [sha_label]} for r in (sha_hits + unprojected_sha_hits))
        else:
            if len(sha_hits) > 1 and topic_name:
                topic_narrowed = [
                    r for r in sha_hits
                    if r["name"] and (r["name"].casefold() == topic_name or r["name"].casefold() in topic_name or topic_name in r["name"].casefold())
                ]
                if len(topic_narrowed) == 1:
                    sha_hits = topic_narrowed
            distinct_banks = {r["bank_id"] for r in sha_hits}
            if len(sha_hits) > 1:
                ambiguity_reason = (
                    "multiple_banks_match_without_bank_scope"
                    if (eff_bank is None and len(distinct_banks) > 1)
                    else "multiple_pages_share_content_hash"
                )
                ambiguous_mm.extend({**r, "matched_by": [sha_label]} for r in sha_hits)
            elif len(sha_hits) == 1:
                hit = sha_hits[0]
                if eff_bank is None and hit["bank_id"] is not None and len({r["bank_id"] for r in parsed_mms if r["bank_id"] is not None}) > 1:
                    other_topic_banks = [
                        r for r in parsed_mms
                        if r["bank_id"] != hit["bank_id"]
                        and topic_name
                        and r["name"]
                        and r["name"].casefold() in topic_name
                    ]
                    if other_topic_banks:
                        ambiguity_reason = "multiple_banks_share_topic_without_bank_scope"
                        ambiguous_mm.append({**hit, "matched_by": [sha_label]})
                    else:
                        matched_mm.append({"id": hit["id"], "bank_id": hit["bank_id"], "matched_by": [sha_label]})
                else:
                    matched_mm.append({"id": hit["id"], "bank_id": hit["bank_id"], "matched_by": [sha_label]})
            elif post_sha and parsed_mms:
                unprojected_content = [r for r in parsed_mms if r["structured_content_sha256"] is None]
                if unprojected_content:
                    ambiguity_reason = "candidate_missing_structured_content_projection"
                    ambiguous_mm.extend(unprojected_content)
                else:
                    diverged = [
                        r for r in parsed_mms
                        if topic_name and r["name"] and (r["name"].casefold() == topic_name or r["name"].casefold() in topic_name)
                    ] or (parsed_mms if (eff_bank and len(parsed_mms) == 1) else [])
                    if diverged:
                        ambiguity_reason = "downstream_page_modified_after_provisional_turn"
                        stale_mm.extend({**r, "expected_post_delta_sha256": post_sha} for r in diverged)

    fact_norms = {
        " ".join(str(f.get("what", "")).split()).strip(".").casefold()
        for f in (recon.get("extracted_fact_summaries") or [])
        if isinstance(f, dict) and f.get("what")
    }
    raw_mem_hits: list[dict[str, Any]] = []
    unprojected_mem_hits: list[dict[str, Any]] = []
    for mu in memory_units or []:
        raw_bank = mu.get("bank_id")
        row_bank = str(raw_bank).strip() if (raw_bank is not None and str(raw_bank).strip()) else None
        if eff_bank and row_bank is not None and row_bank != eff_bank:
            continue
        raw_doc = mu.get("document_id")
        row_doc = str(raw_doc).strip() if (raw_doc is not None and str(raw_doc).strip()) else None
        if eff_doc_id and row_doc is not None and row_doc != eff_doc_id:
            continue
        raw_mu_txt = _clean_hindsight_unit_text(str(mu.get("text", "")))
        mu_txt = " ".join(raw_mu_txt.split()).strip(".").casefold()
        if mu_txt and any(mu_txt == fn or (len(fn) >= 16 and (fn in mu_txt or mu_txt in fn)) for fn in fact_norms):
            hit_mem = {
                "id": str(mu.get("id", "")),
                "bank_id": row_bank,
                "document_id": row_doc,
                "text": mu.get("text"),
                "matched_by": ["extracted_fact_text"],
            }
            if (eff_bank and row_bank is None) or (eff_doc_id and row_doc is None):
                unprojected_mem_hits.append(hit_mem)
            else:
                raw_mem_hits.append(hit_mem)

    mem_banks = {m["bank_id"] for m in raw_mem_hits}
    mem_docs = {m["document_id"] for m in raw_mem_hits if m["document_id"] is not None}
    if unprojected_mem_hits:
        ambiguity_reason = ambiguity_reason or "memory_unit_missing_scope_projection"
        ambiguous_mem.extend(raw_mem_hits + unprojected_mem_hits)
    elif raw_mem_hits and ((eff_bank is None and len(mem_banks) > 1) or (eff_doc_id is None and len(mem_docs) > 1)):
        ambiguity_reason = ambiguity_reason or (
            "multiple_banks_match_memory_units_without_bank_scope"
            if (eff_bank is None and len(mem_banks) > 1)
            else "multiple_documents_match_memory_units_without_document_scope"
        )
        ambiguous_mem.extend(raw_mem_hits)
    else:
        matched_mem.extend(raw_mem_hits)

    if role in ("page_update", "retraction"):
        remediation_ready = len(matched_mm) == 1 and not ambiguous_mm and not stale_mm
    elif role == "retain":
        remediation_ready = len(matched_mem) >= 1 and not ambiguous_mem
    else:
        remediation_ready = not ambiguous_mm and not ambiguous_mem and not stale_mm

    remediation_plan: dict[str, Any] = {
        "role": role,
        "record_id": entry.get("record_id"),
        "remediation_ready": remediation_ready,
        "ambiguity_reason": ambiguity_reason,
    }
    if role in ("page_update", "retraction") and recon.get("prior_document") is not None:
        remediation_plan["prior_document_reference"] = deepcopy(recon["prior_document"])
        remediation_plan["target_mental_models"] = matched_mm if remediation_ready else []
        remediation_plan["ambiguous_mental_model_candidates"] = ambiguous_mm
        remediation_plan["stale_or_diverged_candidates"] = stale_mm
        if remediation_ready:
            remediation_plan["rollback_structured_content"] = deepcopy(recon["prior_document"])
    elif role == "retain":
        remediation_plan["provisional_memory_units"] = matched_mem if remediation_ready else []
        remediation_plan["ambiguous_memory_unit_candidates"] = ambiguous_mem

    return {
        "record_id": entry.get("record_id"),
        "remediation_ready": remediation_ready,
        "ambiguity_reason": ambiguity_reason,
        "matched_mental_models": matched_mm,
        "ambiguous_mental_model_candidates": ambiguous_mm,
        "stale_or_diverged_candidates": stale_mm,
        "matched_memory_units": matched_mem,
        "ambiguous_memory_unit_candidates": ambiguous_mem,
        "remediation_plan": remediation_plan,
    }


def _compute_content_sha256_for_readback(corrected_content: Any) -> str:
    if isinstance(corrected_content, str):
        return _hashlib.sha256(corrected_content.encode("utf-8")).hexdigest()
    return _canonical_json_sha256(corrected_content)


def _validate_bound_readback(
    *,
    resolution_action: str,
    clean_targets: list[str],
    corrected_content: Any,
    verified_downstream_readback: dict[str, Any] | None,
) -> tuple[list[str], str]:
    """Validate that `verified_downstream_readback` carries explicit boolean `verified=True`,
    exact `downstream_target_ids` identity, and exact `pg_content_sha256` / `content_sha256` (`V3-SP4`)."""
    if not isinstance(verified_downstream_readback, dict) or not verified_downstream_readback:
        raise ValueError(
            f"{resolution_action} requires verified_downstream_readback dict confirming committed downstream state"
        )
    v_flag = verified_downstream_readback.get("verified")
    if not isinstance(v_flag, bool) or v_flag is not True:
        raise ValueError(
            f"{resolution_action} requires verified_downstream_readback['verified'] === True (got {v_flag!r})"
        )

    rb_targets: list[str] = []
    raw_tid_list = verified_downstream_readback.get("target_ids")
    if isinstance(raw_tid_list, list):
        rb_targets = [str(x).strip() for x in raw_tid_list if str(x).strip()]
    else:
        for single_key in ("mental_model_id", "document_id", "target_id"):
            sval = verified_downstream_readback.get(single_key)
            if isinstance(sval, str) and sval.strip():
                rb_targets = [sval.strip()]
                break
    if not rb_targets or set(rb_targets) != set(clean_targets):
        raise ValueError(
            f"{resolution_action} readback target mismatch: readback targets {rb_targets!r} != intended {clean_targets!r}"
        )

    expected_sha = _compute_content_sha256_for_readback(corrected_content)
    rb_sha = verified_downstream_readback.get("pg_content_sha256") or verified_downstream_readback.get("content_sha256")
    if not isinstance(rb_sha, str) or len(rb_sha) != 64 or rb_sha.lower() != expected_sha.lower():
        raise ValueError(
            f"{resolution_action} readback content digest mismatch: pg_content_sha256={rb_sha!r} != expected {expected_sha!r}"
        )
    return rb_targets, expected_sha


def begin_review_amendment(
    ledger_path: Path | str,
    *,
    record_id: str,
    reviewer: str,
    notes: str,
    planned_target_ids: list[str] | None = None,
    downstream_target_ids: list[str] | None = None,
    amendment_id: str | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Record non-terminal `applying_amendment` progress BEFORE mutating downstream state (`V2-SP5`, `V3-SP3`).

    Keeps `record_id` inside `pending_review` and mints/preserves `amendment_id` so any interruption,
    concurrent stale approval, or downstream write failure preserves the pending review obligation.
    """
    eff_targets = downstream_target_ids if downstream_target_ids is not None else planned_target_ids
    return resolve_review_ledger_entry(
        ledger_path,
        record_id=record_id,
        resolution_action="applying_amendment",
        reviewer=reviewer,
        notes=notes,
        downstream_target_ids=eff_targets,
        amendment_id=amendment_id,
        expected_version=expected_version,
    )


def resolve_review_ledger_entry(
    ledger_path: Path | str,
    *,
    record_id: str,
    resolution_action: str,
    reviewer: str,
    notes: str,
    corrected_content: Any = None,
    downstream_target_ids: list[str] | None = None,
    verified_downstream_readback: dict[str, Any] | None = None,
    amendment_id: str | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Append a state-CAS-validated, `os.fsync`-committed resolution or `applying_amendment` record.

    Safety rules (`V2-SP5`, `V3-SP3`, `V3-SP4`, `V3-SP5`):
      - State transitions are re-validated on every CAS retry against the latest committed ledger bytes:
        * `approved_as_persisted` is legal ONLY from `pending_review` (NEVER from `applying_amendment` or terminal states).
        * `amended_downstream` and `rolled_back_downstream` REQUIRE prior `applying_amendment` state, matching
          `amendment_id` and `downstream_target_ids`, non-empty `corrected_content`, AND a strictly bound
          `verified_downstream_readback` (`verified is True`, matching target IDs, and matching `pg_content_sha256`).
        * `acknowledged_refusal` is legal ONLY from `refused_not_persisted`.
    """
    if resolution_action not in ALL_REVIEW_LEDGER_ACTIONS:
        raise ValueError(
            f"Unsupported resolution_action {resolution_action!r}; expected one of {sorted(ALL_REVIEW_LEDGER_ACTIONS)}"
        )
    if not reviewer.strip():
        raise ValueError("reviewer must be non-empty")

    clean_targets = [str(tid).strip() for tid in (downstream_target_ids or []) if str(tid).strip()]
    expected_content_sha: str | None = None
    if resolution_action in ("amended_downstream", "rolled_back_downstream"):
        if not clean_targets:
            raise ValueError(f"{resolution_action} requires non-empty downstream_target_ids")
        has_corrected = (
            corrected_content is not None
            and (corrected_content.strip() != "" if isinstance(corrected_content, str) else bool(corrected_content))
        )
        if not has_corrected:
            raise ValueError(f"{resolution_action} requires non-empty corrected_content")
        _, expected_content_sha = _validate_bound_readback(
            resolution_action=resolution_action,
            clean_targets=clean_targets,
            corrected_content=corrected_content,
            verified_downstream_readback=verified_downstream_readback,
        )

    p = Path(ledger_path)
    minted_amendment_id = (
        str(amendment_id).strip()
        if (isinstance(amendment_id, str) and amendment_id.strip())
        else (f"amd-{_uuid.uuid4().hex[:16]}" if resolution_action == "applying_amendment" else None)
    )

    def _build_transition_for_bytes(cur_bytes: bytes) -> tuple[str | None, dict[str, Any]]:
        state = _load_ledger_state_from_bytes(cur_bytes)
        if record_id not in state["entries"]:
            raise KeyError(f"Unknown review ledger record_id: {record_id!r}")
        ent = state["entries"][record_id]
        cur_state = str(ent.get("review_state", ""))
        cur_version = int(ent.get("ledger_version", 1))
        if expected_version is not None and cur_version != int(expected_version):
            raise ValueError(
                f"Stale review ledger version for {record_id!r}: expected {expected_version}, found {cur_version} (state={cur_state!r})"
            )

        # Exact idempotent replay of an already-committed terminal resolution
        if cur_state in VALID_REVIEW_RESOLUTION_ACTIONS and resolution_action == cur_state and expected_version is None:
            prev_res = ent.get("resolution")
            if isinstance(prev_res, dict):
                prev_targets = [str(x) for x in (prev_res.get("downstream_target_ids") or [])]
                prev_amd = prev_res.get("amendment_id")
                rb_amd_replay = (verified_downstream_readback or {}).get("amendment_id")
                amd_replay_ok = (
                    (
                        isinstance(prev_amd, str)
                        and bool(prev_amd.strip())
                        and isinstance(rb_amd_replay, str)
                        and rb_amd_replay.strip() == prev_amd.strip()
                        and (
                            amendment_id is None
                            or (isinstance(amendment_id, str) and amendment_id.strip() == prev_amd.strip())
                        )
                    )
                    if resolution_action in ("amended_downstream", "rolled_back_downstream")
                    else (amendment_id is None or amendment_id == prev_amd)
                )
                if (
                    set(prev_targets) == set(clean_targets)
                    and prev_res.get("corrected_content") == corrected_content
                    and amd_replay_ok
                ):
                    return None, prev_res

        if not _is_legal_ledger_state_step(cur_state, resolution_action):
            raise ValueError(
                f"Invalid or stale review ledger transition for {record_id!r}: cannot apply {resolution_action!r} from current state {cur_state!r}"
            )

        active_amd = ent.get("active_amendment_id")
        active_targets = [str(x) for x in (ent.get("active_amendment_targets") or []) if str(x).strip()]

        if resolution_action == "applying_amendment":
            if active_amd and amendment_id and str(amendment_id).strip() != active_amd:
                raise ValueError(
                    f"Conflicting amendment_id for {record_id!r}: active={active_amd!r}, supplied={amendment_id!r}"
                )
            if active_targets and clean_targets and set(active_targets) != set(clean_targets):
                raise ValueError(
                    f"Conflicting applying_amendment target_ids for {record_id!r}: active={active_targets!r}, supplied={clean_targets!r}"
                )
            eff_amd_id = active_amd or minted_amendment_id
            eff_targets = clean_targets or active_targets
        elif resolution_action in ("amended_downstream", "rolled_back_downstream"):
            if not isinstance(active_amd, str) or not active_amd.strip():
                raise ValueError(
                    f"{resolution_action} for {record_id!r} requires a non-empty active_amendment_id on the entry"
                )
            active_amd_clean = active_amd.strip()
            if amendment_id is not None and (not isinstance(amendment_id, str) or amendment_id.strip() != active_amd_clean):
                raise ValueError(
                    f"Stale or mismatched amendment_id for {record_id!r}: active={active_amd_clean!r}, supplied={amendment_id!r}"
                )
            rb_amd = (verified_downstream_readback or {}).get("amendment_id")
            if not isinstance(rb_amd, str) or not rb_amd.strip() or rb_amd.strip() != active_amd_clean:
                raise ValueError(
                    f"Readback amendment_id {rb_amd!r} missing or does not match active amendment {active_amd_clean!r} for {record_id!r}"
                )
            if active_targets:
                allow_retain_superset = (
                    ent.get("role") == "retain"
                    and resolution_action == "amended_downstream"
                    and set(active_targets) <= set(clean_targets)
                )
                if not allow_retain_superset and set(active_targets) != set(clean_targets):
                    raise ValueError(
                        f"Resolution targets {clean_targets!r} do not match active amendment targets {active_targets!r} for {record_id!r}"
                    )
            eff_amd_id = active_amd_clean
            eff_targets = clean_targets
        else:
            eff_amd_id = None
            eff_targets = clean_targets

        is_progress = resolution_action in NON_TERMINAL_REVIEW_PROGRESS_ACTIONS
        res_body: dict[str, Any] = {
            "record_type": "review_progress" if is_progress else "review_resolution",
            "record_id": record_id,
            "review_state": resolution_action,
            "prior_review_state": cur_state,
            "ledger_version": cur_version + 1,
            "amendment_id": eff_amd_id,
            "durability_mode": _ledger_durability_mode(),
            "resolved_at_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "reviewer": reviewer.strip(),
            "notes": notes,
            "downstream_target_ids": eff_targets,
            "corrected_content": corrected_content,
            "corrected_content_sha256": expected_content_sha,
            "verified_downstream_readback": verified_downstream_readback,
        }
        res_record = {**res_body, "entry_sha256": _canonical_json_sha256(res_body)}
        return json.dumps(res_record, ensure_ascii=False) + "\n", res_record

    committed = _atomic_append_fsync_line(p, _build_transition_for_bytes)
    assert committed is not None
    return committed


class GatewayBranchTelemetry:
    """Thread-safe execution counters for every gateway repair, retry, and refusal branch."""

    def __init__(self) -> None:
        self._lock = _threading.Lock()
        self.turns_total = 0
        self.roles_seen: dict[str, int] = {}
        self.branch_counts: dict[str, int] = {b: 0 for b in IMPLEMENTED_GATEWAY_BRANCHES}
        self.status_counts: dict[str, int] = {
            "passed_checks": 0,
            "uncertain_review": 0,
            "rejected_confirmed_violation": 0,
            "rejected_schema": 0,
        }

    def record(self, outcome: dict[str, Any], *, role: str, used_thinking: bool, schema_upgraded: bool) -> None:
        with self._lock:
            self.turns_total += 1
            self.roles_seen[role] = self.roles_seen.get(role, 0) + 1
            if used_thinking:
                self.branch_counts["thinking_phase1"] += 1
            if schema_upgraded:
                self.branch_counts["delta_schema_upgrade"] += 1
            for r_kind in outcome.get("repairs_applied", []):
                if r_kind in self.branch_counts:
                    self.branch_counts[r_kind] += 1
            if outcome.get("critic_retried"):
                self.branch_counts["critic_retry_triggered"] += 1
                if outcome.get("selected_attempt") == 2 and outcome.get("verification_status") == "passed_checks":
                    self.branch_counts["critic_retry_resolved_passed_checks"] += 1
            if outcome.get("review_ledger_recorded"):
                self.branch_counts["durable_review_ledger_recorded"] += 1
            v_stat = outcome.get("verification_status", "passed_checks")
            self.status_counts[v_stat] = self.status_counts.get(v_stat, 0) + 1
            if v_stat == "uncertain_review":
                self.branch_counts["uncertain_review_non_destructive"] += 1
            elif v_stat == "rejected_confirmed_violation":
                self.branch_counts["confirmed_violation_http422_refusal"] += 1
            elif v_stat == "rejected_schema":
                self.branch_counts["schema_error_http502_refusal"] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            exercised = sorted(k for k, v in self.branch_counts.items() if v > 0)
            unexercised = sorted(k for k, v in self.branch_counts.items() if v == 0)
            return {
                "turns_total": self.turns_total,
                "roles_seen": dict(sorted(self.roles_seen.items())),
                "status_counts": dict(self.status_counts),
                "branch_counts": dict(self.branch_counts),
                "exercised_branches": exercised,
                "unexercised_branches": unexercised,
                "all_implemented_branches_exercised": len(unexercised) == 0,
            }


def _check_json_schema_strict(schema: dict[str, Any] | None, text: str) -> str | None:
    if schema is None:
        return None
    from jsonschema import Draft202012Validator, ValidationError
    from hindsight_verifiers import strict_json_loads

    try:
        parsed = strict_json_loads(text)
        Draft202012Validator(schema).validate(parsed)
        return None
    except (ValueError, ValidationError) as exc:
        return str(exc)


def resolve_gateway_turn(
    *,
    role: str,
    messages: list[dict[str, Any]],
    effective_schema: dict[str, Any] | None,
    validation_schema: dict[str, Any] | None,
    attempt1_raw_combined: str,
    attempt1_finish_reason: str = "stop",
    max_retries: int = 1,
    run_retry_fn: Any = None,
    telemetry: GatewayBranchTelemetry | None = None,
    used_thinking: bool = False,
    schema_upgraded: bool = False,
    review_ledger_path: Path | str | None = None,
    request_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute the Explicit Gateway Failure Contract (strictly <= 1 critic retry).

    Contract rules:
      1. `passed_checks`: 0 confirmed violations and 0 uncertain issues and valid schema -> HTTP 200,
         `persist_allowed=True` (schema valid and no implemented check fired).
      2. `uncertain_review`: 0 confirmed violations, >=1 heuristic/ambiguous review signals, and
         valid schema -> at most 1 retry attempted; if still `uncertain_review`, commits an
         `os.fsync`-durable review ledger entry FIRST, then returns HTTP 200 with
         `verification_status="uncertain_review"`, `provisional_review_required=True`, and
         mixed facts preserved intact (never destructively rejected or deleted). If durable
         ledger persistence fails (`OSError`), fails closed with HTTP 503 (`persist_allowed=False`).
      3. `rejected_confirmed_violation`: >=1 confirmed fidelity/contract violations remain after
         the bounded 1-shot retry -> refuses with HTTP 422 (`persist_allowed=False`), NEVER
         silently falling back to Attempt 1 as HTTP 200.
      4. `rejected_schema`: JSON parse or JSON Schema validation fails after bounded retry ->
         refuses with HTTP 502 (`persist_allowed=False`).
    """
    bounded_retries = min(max(0, int(max_retries)), MAX_CRITIC_RETRIES)
    gw1 = postprocess_and_verify(role, messages, effective_schema, attempt1_raw_combined)
    sch_err_1 = _check_json_schema_strict(validation_schema, gw1["content"])
    if sch_err_1 and gw1["verification_status"] != "rejected_schema":
        gw1 = {
            **gw1,
            "ok": False,
            "verification_status": "rejected_schema",
            "confirmed_violations": gw1["confirmed_violations"] + [f"schema_error:{sch_err_1}"],
            "issues": gw1["issues"] + [f"schema_error:{sch_err_1}"],
            "critic_feedback": f"Your JSON failed schema validation ({sch_err_1}). Emit strictly valid JSON matching the schema.",
        }

    if gw1["verification_status"] == "passed_checks" and sch_err_1 is None:
        out = {
            "http_status": 200,
            "verification_status": "passed_checks",
            "persist_allowed": True,
            "provisional_review_required": False,
            "selected_attempt": 1,
            "attempt_count": 1,
            "critic_retried": False,
            "content": gw1["content"],
            "reasoning_content": gw1["reasoning_content"],
            "finish_reason": attempt1_finish_reason,
            "confirmed_violations": [],
            "uncertain_issues": [],
            "gateway_issues": [],
            "repairs_applied": list(gw1["repairs_applied"]),
            "schema_error": None,
            "attempt1_summary": {
                "verification_status": gw1["verification_status"],
                "confirmed_violations": gw1["confirmed_violations"],
                "uncertain_issues": gw1["uncertain_issues"],
            },
            "attempt2_summary": None,
        }
        if telemetry is not None:
            telemetry.record(out, role=role, used_thinking=used_thinking, schema_upgraded=schema_upgraded)
        return out

    critic_retried = False
    gw2: dict[str, Any] | None = None
    sch_err_2: str | None = None
    retry_finish = attempt1_finish_reason

    if bounded_retries >= 1 and gw1["critic_feedback"] and callable(run_retry_fn):
        critic_retried = True
        retry_msgs = build_critic_retry_messages(messages, gw1["content"], gw1["critic_feedback"])
        retry_res = run_retry_fn(retry_msgs)
        if isinstance(retry_res, dict) and not retry_res.get("cancelled") and isinstance(retry_res.get("raw_combined"), str):
            retry_finish = retry_res.get("finish", attempt1_finish_reason)
            gw2 = postprocess_and_verify(role, messages, effective_schema, retry_res["raw_combined"])
            sch_err_2 = _check_json_schema_strict(validation_schema, gw2["content"])
            if sch_err_2 and gw2["verification_status"] != "rejected_schema":
                gw2 = {
                    **gw2,
                    "ok": False,
                    "verification_status": "rejected_schema",
                    "confirmed_violations": gw2["confirmed_violations"] + [f"schema_error:{sch_err_2}"],
                    "issues": gw2["issues"] + [f"schema_error:{sch_err_2}"],
                }

    a1_summary = {
        "verification_status": gw1["verification_status"],
        "confirmed_violations": gw1["confirmed_violations"],
        "uncertain_issues": gw1["uncertain_issues"],
    }
    a2_summary = (
        {
            "verification_status": gw2["verification_status"],
            "confirmed_violations": gw2["confirmed_violations"],
            "uncertain_issues": gw2["uncertain_issues"],
        }
        if gw2 is not None
        else None
    )
    combined_repairs = list(dict.fromkeys(list(gw1["repairs_applied"]) + (list(gw2["repairs_applied"]) if gw2 else [])))

    # 1. Did Attempt 2 resolve cleanly to `passed_checks`?
    if gw2 is not None and gw2["verification_status"] == "passed_checks" and sch_err_2 is None:
        out = {
            "http_status": 200,
            "verification_status": "passed_checks",
            "persist_allowed": True,
            "provisional_review_required": False,
            "selected_attempt": 2,
            "attempt_count": 2,
            "critic_retried": True,
            "content": gw2["content"],
            "reasoning_content": gw2["reasoning_content"],
            "finish_reason": retry_finish,
            "confirmed_violations": [],
            "uncertain_issues": [],
            "gateway_issues": [],
            "repairs_applied": combined_repairs,
            "schema_error": None,
            "attempt1_summary": a1_summary,
            "attempt2_summary": a2_summary,
        }
        if telemetry is not None:
            telemetry.record(out, role=role, used_thinking=used_thinking, schema_upgraded=schema_upgraded)
        return out

    def _finalize_non_verified(out_dict: dict[str, Any]) -> dict[str, Any]:
        if review_ledger_path is not None:
            try:
                rec = append_durable_review_ledger(
                    review_ledger_path,
                    role=role,
                    messages=messages,
                    outcome=out_dict,
                    attempt1_proposed_content=gw1["content"],
                    attempt2_proposed_content=gw2["content"] if gw2 is not None else None,
                    request_metadata=request_metadata,
                )
                out_dict["review_ledger_recorded"] = True
                out_dict["review_record_id"] = rec["record_id"]
                out_dict["review_state"] = rec["review_state"]
            except OSError as exc:
                failed_out = {
                    **out_dict,
                    "http_status": 503,
                    "verification_status": "rejected_ledger_persistence_failure",
                    "persist_allowed": False,
                    "provisional_review_required": False,
                    "selected_attempt": None,
                    "content": None,
                    "reasoning_content": None,
                    "finish_reason": "error",
                    "review_ledger_recorded": False,
                    "review_record_id": None,
                    "ledger_error": f"{type(exc).__name__}: {exc}",
                }
                if telemetry is not None:
                    telemetry.record(failed_out, role=role, used_thinking=used_thinking, schema_upgraded=schema_upgraded)
                return failed_out
        else:
            out_dict["review_ledger_recorded"] = False
            out_dict["review_record_id"] = None
        if telemetry is not None:
            telemetry.record(out_dict, role=role, used_thinking=used_thinking, schema_upgraded=schema_upgraded)
        return out_dict

    # 2. Did Attempt 2 resolve to `uncertain_review` (0 confirmed violations, valid schema)?
    if gw2 is not None and gw2["verification_status"] == "uncertain_review" and sch_err_2 is None:
        return _finalize_non_verified({
            "http_status": 200,
            "verification_status": "uncertain_review",
            "persist_allowed": True,
            "provisional_review_required": True,
            "selected_attempt": 2,
            "attempt_count": 2,
            "critic_retried": True,
            "content": gw2["content"],
            "reasoning_content": gw2["reasoning_content"],
            "finish_reason": retry_finish,
            "confirmed_violations": [],
            "uncertain_issues": list(gw2["uncertain_issues"]),
            "gateway_issues": list(gw2["uncertain_issues"]),
            "repairs_applied": combined_repairs,
            "schema_error": None,
            "attempt1_summary": a1_summary,
            "attempt2_summary": a2_summary,
        })

    # 3. Did Attempt 1 have 0 confirmed violations (`uncertain_review`) and valid schema?
    #    Do NOT treat heuristic uncertainty as a destructive rejection!
    if gw1["verification_status"] == "uncertain_review" and sch_err_1 is None:
        return _finalize_non_verified({
            "http_status": 200,
            "verification_status": "uncertain_review",
            "persist_allowed": True,
            "provisional_review_required": True,
            "selected_attempt": 1,
            "attempt_count": 2 if critic_retried else 1,
            "critic_retried": critic_retried,
            "content": gw1["content"],
            "reasoning_content": gw1["reasoning_content"],
            "finish_reason": attempt1_finish_reason,
            "confirmed_violations": [],
            "uncertain_issues": list(gw1["uncertain_issues"]),
            "gateway_issues": list(gw1["uncertain_issues"]),
            "repairs_applied": list(gw1["repairs_applied"]),
            "schema_error": None,
            "attempt1_summary": a1_summary,
            "attempt2_summary": a2_summary,
        })

    # 4. Schema failure on all executed attempts -> HTTP 502 (never persisted)
    latest_gw = gw2 if gw2 is not None else gw1
    latest_sch_err = sch_err_2 if gw2 is not None else sch_err_1
    if gw1["verification_status"] == "rejected_schema" and (
        gw2 is None or gw2["verification_status"] == "rejected_schema"
    ):
        err_detail = latest_sch_err or "; ".join(latest_gw["confirmed_violations"]) or "invalid_json_schema"
        return _finalize_non_verified({
            "http_status": 502,
            "verification_status": "rejected_schema",
            "persist_allowed": False,
            "provisional_review_required": False,
            "selected_attempt": None,
            "attempt_count": 2 if critic_retried else 1,
            "critic_retried": critic_retried,
            "content": None,
            "reasoning_content": None,
            "finish_reason": "error",
            "confirmed_violations": list(latest_gw["confirmed_violations"]),
            "uncertain_issues": list(latest_gw["uncertain_issues"]),
            "gateway_issues": list(latest_gw["issues"]),
            "repairs_applied": combined_repairs,
            "schema_error": err_detail,
            "attempt1_summary": a1_summary,
            "attempt2_summary": a2_summary,
        })

    # 5. Confirmed fidelity/contract violation unresolved after retry -> HTTP 422 refusal (never HTTP 200!)
    active_violations = list(gw2["confirmed_violations"]) if (gw2 is not None and gw2["confirmed_violations"]) else list(gw1["confirmed_violations"])
    return _finalize_non_verified({
        "http_status": 422,
        "verification_status": "rejected_confirmed_violation",
        "persist_allowed": False,
        "provisional_review_required": False,
        "selected_attempt": None,
        "attempt_count": 2 if critic_retried else 1,
        "critic_retried": critic_retried,
        "content": None,
        "reasoning_content": None,
        "finish_reason": "content_filter",
        "confirmed_violations": active_violations,
        "uncertain_issues": list(latest_gw["uncertain_issues"]),
        "gateway_issues": active_violations + list(latest_gw["uncertain_issues"]),
        "repairs_applied": combined_repairs,
        "schema_error": None,
        "attempt1_summary": a1_summary,
        "attempt2_summary": a2_summary,
    })


def _cli_main() -> None:
    ap = _argparse.ArgumentParser(description="Inspect and resolve Spark Gateway review_queue.jsonl entries.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List review ledger entries by state")
    p_list.add_argument("--ledger", type=Path, required=True)

    p_insp = sub.add_parser("inspect", help="Print full entry including reconstruction context")
    p_insp.add_argument("--ledger", type=Path, required=True)
    p_insp.add_argument("--record-id", required=True)

    p_res = sub.add_parser("resolve", help="Append an audited resolution or progress record for an entry")
    p_res.add_argument("--ledger", type=Path, required=True)
    p_res.add_argument("--record-id", required=True)
    p_res.add_argument("--action", required=True, choices=sorted(ALL_REVIEW_LEDGER_ACTIONS))
    p_res.add_argument("--reviewer", required=True)
    p_res.add_argument("--notes", required=True)
    p_res.add_argument("--target-id", action="append", default=[])
    p_res.add_argument("--corrected-content", default=None)
    p_res.add_argument("--readback-json", default=None)
    p_res.add_argument("--amendment-id", default=None)
    p_res.add_argument("--expected-version", type=int, default=None)

    args = ap.parse_args()
    if args.cmd == "list":
        st = load_review_ledger_state(args.ledger)
        print(json.dumps({
            "pending_review_count": len(st["pending_review"]),
            "applying_amendment_count": len(st["applying_amendment"]),
            "resolved_count": len(st["resolved"]),
            "refused_count": len(st["refused"]),
            "corrupt_line_count": len(st["corrupt_lines"]),
            "pending_record_ids": [e["record_id"] for e in st["pending_review"]],
            "applying_record_ids": [e["record_id"] for e in st["applying_amendment"]],
            "resolved_record_ids": [e["record_id"] for e in st["resolved"]],
        }, indent=2))
    elif args.cmd == "inspect":
        st = load_review_ledger_state(args.ledger)
        print(json.dumps(st["entries"][args.record_id], indent=2, ensure_ascii=False))
    elif args.cmd == "resolve":
        readback_obj = json.loads(args.readback_json) if args.readback_json else None
        rec = resolve_review_ledger_entry(
            args.ledger,
            record_id=args.record_id,
            resolution_action=args.action,
            reviewer=args.reviewer,
            notes=args.notes,
            corrected_content=args.corrected_content,
            downstream_target_ids=args.target_id,
            verified_downstream_readback=readback_obj,
            amendment_id=args.amendment_id,
            expected_version=args.expected_version,
        )
        print(json.dumps(rec, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _cli_main()
