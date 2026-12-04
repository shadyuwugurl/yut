"""Deterministic, step-by-step symbolic <think> traces for Spark-X2.6-4B.

Autoregressive chain-of-thought only helps a 4B model when intermediate tokens
compute the answer *before* committing to JSON:
  1. Extract anchor/constraints from prompt
  2. Evaluate each candidate clause/row/fact step-by-step (KEEP / DROP / MIXED / DATE / ACTOR)
  3. Emit final operation/citation plan, then close </think>.

All traces fit inside ~50-165 tokens (`reasoning_effort='low'`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any

THINKING_ROLES = frozenset({
    "retain",
    "consolidation",
    "page_update",
    "retraction",
    "closing_answer",
    "initial_page",
    "generic_json_edit",
})

FAST_ROLES = frozenset({
    "query_rewrite",
    "followup_call",
    "dedup",
    "length_rewrite",
    "structured_final",
})

_ANCHOR_RE = re.compile(
    r"(?:Event Date|Reference Date|Anchor Date|Current Date|Timestamp|Date)\s*[:=]\s*"
    r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2}))?)",
    re.I,
)
_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})"
)
_PASSIVE_CUE_RE = re.compile(
    r"\b(?:is|was|are|were)\s+(?:stored|kept|housed|located|placed|parked|archived)\s+(?:in|at|on)\b",
    re.I,
)


def should_enable_thinking(role: str) -> bool:
    """Return True if role uses bounded `reasoning_effort='low'` thinking by default."""
    return role in THINKING_ROLES


def _short(text: str, limit: int = 48) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def _extract_anchor_math(user_text: str, explicit_anchor: str | None = None) -> str:
    raw = explicit_anchor
    if not raw:
        m = _ANCHOR_RE.search(user_text) or _ISO_RE.search(user_text)
        raw = (m.group(1) if m.lastindex else m.group(0)) if m else None
    if not raw:
        return "Anchor: none"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            utc_dt = dt.astimezone(timezone.utc)
            y_utc = (utc_dt.date() - timedelta(days=1)).isoformat()
            two_utc = (utc_dt.date() - timedelta(days=2)).isoformat()
            if dt.date() != utc_dt.date():
                y_loc = (dt.date() - timedelta(days=1)).isoformat()
                return (
                    f"Anchor: {raw} -> UTC {utc_dt.strftime('%Y-%m-%d %H:%M')} "
                    f"(local_day={dt.date().isoformat()}, utc_day={utc_dt.date().isoformat()}, "
                    f"-1d_local={y_loc}, -1d_utc={y_utc})"
                )
            return f"Anchor: {utc_dt.date().isoformat()} (-1d={y_utc}, -2d={two_utc})"
        y_day = (dt.date() - timedelta(days=1)).isoformat()
        return f"Anchor: {dt.date().isoformat()} (-1d={y_day})"
    except ValueError:
        return f"Anchor: {raw}"


def build_retain_trace(
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
    event_date: str | None = None,
) -> str:
    user_text = messages[-1]["content"]
    lines = [_extract_anchor_math(user_text, explicit_anchor=event_date)]
    if _PASSIVE_CUE_RE.search(user_text):
        lines.append("Agency: passive location/storage without 'by <Actor>' -> do not attribute owner as storage actor")
    if target and isinstance(target.get("facts"), list):
        if any(
            isinstance(f.get("occurred_start"), str)
            and f["occurred_start"].endswith("T00:00:00+00:00")
            and isinstance(f.get("occurred_end"), str)
            and f["occurred_end"].endswith("T23:59:59+00:00")
            for f in target["facts"]
        ):
            lines.append("DateOnly: keep date-only events without prose clock")
        steps = []
        for i, f in enumerate(target["facts"][:8], 1):
            kind = f.get("fact_kind", "conversation")
            when = f.get("when", "N/A")
            who = f.get("who", "N/A")
            where = f.get("where", "N/A")
            what_snip = _short(str(f.get("what", "")), 42)
            steps.append(f"F{i}('{what_snip}' -> {kind}, when={when}, who={who}, where={where})")
        lines.append("Audit: " + "; ".join(steps))
    return " | ".join(lines)


def build_consolidation_trace(
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
) -> str:
    lines = ["Rules: 1-facet atomic new items; omit observation_text when effect=unrelated"]
    if target and isinstance(target.get("facts"), list):
        steps = []
        for f in target["facts"][:6]:
            fid = f.get("fact_id", "?")
            rel = [
                f"{e.get('observation_id')}:{e.get('effect')}"
                for e in f.get("existing", [])
                if e.get("effect") != "unrelated"
            ]
            unrel = sum(1 for e in f.get("existing", []) if e.get("effect") == "unrelated")
            steps.append(
                f"{fid}[rel={','.join(rel) or '0'},unrel={unrel},adds={f.get('adds')},new={len(f.get('new', []))}]"
            )
        lines.append("Audit: " + "; ".join(steps))
    return " | ".join(lines)


def _split_block_units(text: str) -> list[str]:
    if "\n" in text:
        return [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def build_retraction_trace(
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
    document: dict[str, Any] | None = None,
    expected_document: dict[str, Any] | None = None,
) -> str:
    lines = ["Rules: keep STILL-SUPPORTED restatements & unlisted facts; never copy other blocks"]
    if document and expected_document:
        exp_secs = {s["id"]: {b["id"]: b["text"] for b in s.get("blocks", [])} for s in expected_document.get("sections", [])}
        verdicts = []
        for sec in document.get("sections", [])[:4]:
            sid = sec["id"]
            if sid not in exp_secs:
                verdicts.append(f"sec {sid}: ALL_DROPPED -> remove_section")
                continue
            for blk in sec.get("blocks", [])[:5]:
                bid = blk["id"]
                if bid not in exp_secs[sid]:
                    verdicts.append(f"{sid}/{bid}: DROP_BLOCK")
                elif exp_secs[sid][bid] == blk["text"]:
                    verdicts.append(f"{sid}/{bid}: KEEP_ALL")
                else:
                    old_u = _split_block_units(blk["text"])
                    new_u = _split_block_units(exp_secs[sid][bid])
                    verdicts.append(f"{sid}/{bid}: EDIT({len(old_u)}->{len(new_u)} units)")
        lines.append("Blocks: " + "; ".join(verdicts))
    if target and isinstance(target.get("operations"), list):
        ops = target["operations"]
        lines.append(
            "Ops: [" + ", ".join(f"{o.get('op')}:{o.get('section_id')}/{o.get('block_id', '*')}" for o in ops[:6]) + "]"
            if ops else "Ops: []"
        )
    return " | ".join(lines)


def build_page_update_trace(
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
    document: dict[str, Any] | None = None,
    expected_document: dict[str, Any] | None = None,
) -> str:
    lines = ["Rules: apply only active changes; keep rejected/backfill non-active; retain dated prior state"]
    if document and expected_document:
        exp_secs = {s["id"]: {b["id"]: b["text"] for b in s.get("blocks", [])} for s in expected_document.get("sections", [])}
        verdicts = []
        for sec in document.get("sections", [])[:4]:
            sid = sec["id"]
            for blk in sec.get("blocks", [])[:5]:
                bid = blk["id"]
                changed = exp_secs.get(sid, {}).get(bid) != blk["text"]
                verdicts.append(f"{sid}/{bid}:{'UPDATE' if changed else 'KEEP'}")
        lines.append("Blocks: " + ", ".join(verdicts))
    if target and isinstance(target.get("operations"), list):
        ops = target["operations"]
        lines.append(
            "Ops: [" + ", ".join(f"{o.get('op')}:{o.get('section_id')}/{o.get('block_id', '*')}" for o in ops[:6]) + "]"
        )
    return " | ".join(lines)


def build_reflect_closing_trace(
    role: str,
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
) -> str:
    parts = [f"Role: {role}"]
    if target and isinstance(target, dict):
        found = target.get("answer_found", True)
        mids = target.get("memory_ids", [])
        oids = target.get("observation_ids", [])
        pids = target.get("mental_model_ids", [])
        parts.append(f"Evidence: answer_found={found}, m={mids}, o={oids}, p={pids}")
        if not found:
            parts.append("Policy: state unestablished from retrieved results; do not assert falsity")
        elif role == "initial_page":
            parts.append("Policy: emit ## heading and preserve all retrieved current + historical facts")
    return " | ".join(parts)


def build_generic_edit_trace(
    schema_keys: list[str],
    unit_decisions: list[tuple[str, str]],
) -> str:
    steps = [f"u{i+1}:{decision}('{_short(unit, 32)}')" for i, (unit, decision) in enumerate(unit_decisions[:6])]
    return (
        f"Schema keys={schema_keys} | Audit: " + "; ".join(steps) +
        " | Output surviving source text only, never prompt instructions."
    )


def build_reasoning_trace(
    role: str,
    messages: list[dict[str, Any]],
    target: Any = None,
    document: dict[str, Any] | None = None,
    expected_document: dict[str, Any] | None = None,
    event_date: str | None = None,
) -> str:
    """Build bounded step-by-step reasoning_content for Spark-X2.6-4B, or '' for fast roles."""
    if role in FAST_ROLES:
        return ""
    parsed_target = target
    if isinstance(target, str):
        try:
            parsed_target = json.loads(target)
        except ValueError:
            parsed_target = None
    if role == "retain":
        return build_retain_trace(messages, parsed_target, event_date=event_date)
    if role == "consolidation":
        return build_consolidation_trace(messages, parsed_target)
    if role == "retraction":
        return build_retraction_trace(
            messages, parsed_target, document=document, expected_document=expected_document
        )
    if role == "page_update":
        return build_page_update_trace(
            messages, parsed_target, document=document, expected_document=expected_document
        )
    if role in ("closing_answer", "initial_page"):
        return build_reflect_closing_trace(role, messages, parsed_target)
    return ""
