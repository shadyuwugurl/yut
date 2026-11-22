"""Reproducible Stock Hindsight Consumer Fault-Injection & PostgreSQL Lifecycle Probe Harness (`F03`, `SP6`, `SP7`, `V3-SP3..SP6`).

Exercises the unmodified stock Hindsight container (`ghcr.io/vectorize-io/hindsight@sha256:60fcc7b8...`)
and its embedded PostgreSQL database end-to-end against a local HTTP gateway running the real
`hindsight_writer_gateway` + `hindsight_verifiers` + `os.fsync` (file + POSIX parent directory) durable
`review_queue.jsonl` contract:

  1. `probe_1_refused_retain`: `retain` confirmed violation -> `HTTP 422`, `0` facts persisted,
     terminal `async_operations` state recorded, durable refusal entry committed.
  2. `probe_2_uncertain_retain`: `retain` multi-actor partial extraction -> `HTTP 200 uncertain_review`,
     valid extracted fact persisted while omitted `Henrik Lind` claim fails `_assess_claim_equivalence`,
     `begin_review_amendment` enters `applying_amendment`, follow-up `POST /memories` ingests the omitted
     `Henrik Lind` unit, PostgreSQL readback verifies BOTH `memory_units` via `_assess_claim_equivalence`,
     and `resolve_review_ledger_entry` closes via bound `amended_downstream`.
  3. `probe_3_refused_page_update`: `page_update` confirmed violation -> `HTTP 422`, prior `mental_models`
     `content` & `structured_content` preserved intact, `async_operations` reaches `failed`.
  4. `probe_4_uncertain_page_update_and_resolution`: `page_update` unintegrated supporting fact ->
     `HTTP 200 uncertain_review`, `os.fsync` `pending_review` record committed before HTTP 200,
     `locate_downstream_records_for_entry` matches the live PostgreSQL `mental_models` row by
     `structured_content` SHA-256 and produces `rollback_structured_content`, `begin_review_amendment`
     records `applying_amendment`, downstream refresh integrates the fact, and `resolve_review_ledger_entry`
     transitions state to `amended_downstream` with bound `pg_content_sha256` and `amendment_id`.
  5. `probe_5_refused_unresolved_retraction`: `retraction` leaving withdrawn claim in document ->
     `HTTP 422`, prior `mental_models` content & `based_on` grounding IDs preserved unpruned,
     `async_operations` reaches terminal state with `delta_ops_applied=0` (`content_preserved_no_new_facts`).
  6. `probe_6_refused_overdelete_retraction`: `retraction` deleting surviving claims -> `HTTP 422`,
     surviving claims & grounding IDs preserved unpruned, `async_operations` reaches terminal state
     with `delta_ops_applied=0` (`content_preserved_no_new_facts`).
  7. `probe_7_surgical_critic_retry_retraction`: `retraction` Attempt 1 fails -> 1-shot Critic Retry
     Attempt 2 surgically removes ONLY the withdrawn claim while preserving all surviving claims ->
     `HTTP 200 passed_checks`, `async_operations` reaches `completed`, retracted grounding pruned cleanly.
  8. `probe_8_ledger_storage_failure_fail_closed`: simulated `OSError` on `os.fsync` during an
     `uncertain_review` turn -> gateway fails closed with `HTTP 503` (`rejected_ledger_persistence_failure`,
     `persist_allowed=False`), PostgreSQL state untouched, `async_operations` reaches `failed`.
  9. `probe_9_uncertain_retraction_and_resolution`: `retraction` removing the withdrawn claim while
     weakening a surviving claim with conditional grammar (`Provided that ...`) -> `HTTP 200 uncertain_review`,
     auditor rejects conditional weakening via `_assess_claim_equivalence` (never approving surviving keywords),
     `begin_review_amendment` enters `applying_amendment`, stale `approved_as_persisted` and unbound readbacks
     are rejected (`ValueError`), clean `POST .../refresh {"mode": "full"}` restores unconditional surviving
     claims with withdrawn claims & grounding absent, and `resolve_review_ledger_entry` closes via bound
     `amended_downstream`.

Scope & durability disclosure:
  This harness sets `HINDSIGHT_API_DECISION_MODEL_PROVIDER=none`, `HINDSIGHT_API_RERANKER_PROVIDER=rrf`,
  and `HINDSIGHT_API_LLM_MAX_RETRIES=1` (`INITIAL_BACKOFF=0.1`, `MAX_BACKOFF=0.2`) so deterministic
  consumer HTTP/DB state transitions can be tested with zero external API calls (`$0.00`). It verifies
  the stock Hindsight consumer + PostgreSQL + POSIX file-and-parent-dir `os.fsync` ledger contract under
  process-level fault injection, not live GPU model weights, hosted decision-model routing, or physical
  host power-loss hardware testing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
from unittest import mock
import urllib.error
import urllib.request

PROD_DIR = Path(__file__).resolve().parent
QUAL_DIR = PROD_DIR.parent
for _p in (str(QUAL_DIR), str(PROD_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hindsight_verifiers as hv  # noqa: E402
import hindsight_writer_gateway as hwg  # noqa: E402

PINNED_IMAGE = "ghcr.io/vectorize-io/hindsight@sha256:60fcc7b8134723e83b2caa2b6feeb98fdefa99aa4265e3c483011a31657207b9"
DEFAULT_CONTAINER_NAME = "hindsight-spark-v5-consumer-probes-scratch"


def sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def http_json(
    base: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    req = urllib.request.Request(
        base + path,
        method=method,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as err:
        status, raw = err.code, err.read()
    elapsed_s = round(time.monotonic() - t0, 4)
    parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
    return {"status": status, "elapsed_s": elapsed_s, "body": parsed}


def wait_engine_ready(url: str, timeout_s: float = 150.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            r = http_json(url, "GET", "/version", timeout=5.0)
            if r["status"] == 200 and isinstance(r["body"], dict) and r["body"].get("api_version"):
                return r["body"]
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.0)
    raise RuntimeError(f"Hindsight engine at {url} did not become ready within {timeout_s}s: {last_err}")


def wait_operation_terminal(
    engine_url: str,
    bank_id: str,
    op_id: str,
    *,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Poll `/operations/{op_id}` until it reaches any terminal status (`completed`, `failed`, `cancelled`)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = http_json(engine_url, "GET", f"/v1/default/banks/{bank_id}/operations/{op_id}", timeout=15.0)
        if r["status"] == 200 and isinstance(r["body"], dict):
            st = r["body"].get("status")
            if st in ("completed", "failed", "cancelled"):
                return r["body"]
        time.sleep(0.5)
    raise RuntimeError(f"Operation {op_id} did not reach terminal status within {timeout_s}s")


def wait_all_operations_settled(engine_url: str, bank_id: str, timeout_s: float = 120.0) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = http_json(engine_url, "GET", f"/v1/default/banks/{bank_id}/operations?limit=100&offset=0", timeout=15.0)
        if r["status"] == 200 and isinstance(r["body"], (dict, list)):
            ops = r["body"] if isinstance(r["body"], list) else (r["body"].get("operations") or r["body"].get("items") or [])
            active = [o for o in ops if o.get("status") in ("pending", "running", "in_progress", "queued", "processing")]
            if not active:
                return ops
        time.sleep(0.5)
    raise RuntimeError(f"Operations for bank {bank_id} did not settle within {timeout_s}s")


def pg_snapshot(container: str, bank_id: str) -> dict[str, Any]:
    """Query PostgreSQL directly inside the disposable container for full row & operation-state truth."""
    helper = (
        "import glob, json, os, subprocess, sys\n"
        "bank_id = sys.argv[1].replace(\"'\", \"''\")\n"
        "info = json.load(open(sorted(glob.glob('/home/hindsight/.pg0/instances/*/instance.json'))[0], encoding='utf-8'))\n"
        "psql = sorted(glob.glob('/home/hindsight/.pg0/installation/**/bin/psql', recursive=True))[-1]\n"
        "env = {**os.environ, 'PGPASSWORD': str(info['password'])}\n"
        "flags = ['-h', '127.0.0.1', '-p', str(info['port']), '-U', str(info['username']), '-d', str(info['database']), '-Atc']\n"
        "def q(sql):\n"
        "    out = subprocess.check_output([psql, *flags, sql], env=env, text=True).strip()\n"
        "    return json.loads(out) if out else []\n"
        "docs = q(f\"SELECT COALESCE(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT id, created_at FROM documents WHERE bank_id='{bank_id}' ORDER BY created_at, id) t;\")\n"
        "units = q(f\"SELECT COALESCE(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT id, bank_id, document_id, fact_type, text, event_date, source_memory_ids FROM memory_units WHERE bank_id='{bank_id}' ORDER BY created_at, id) t;\")\n"
        "mms = q(f\"SELECT COALESCE(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT id, bank_id, name, content, structured_content, reflect_response, last_refreshed_at, last_refresh_failed_at FROM mental_models WHERE bank_id='{bank_id}' ORDER BY id) t;\")\n"
        "ops = q(f\"SELECT COALESCE(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT operation_id, operation_type, status, retry_count, error_message, result_metadata, created_at, completed_at FROM async_operations WHERE bank_id='{bank_id}' ORDER BY created_at) t;\")\n"
        "print(json.dumps({'documents': docs, 'memory_units': units, 'mental_models': mms, 'async_operations': ops}))\n"
    )
    raw = subprocess.check_output(["docker", "exec", container, "python3", "-c", helper, bank_id], text=True).strip()
    return json.loads(raw.splitlines()[-1])


def extract_based_on_ids(mm_row: dict[str, Any]) -> list[str]:
    rr = mm_row.get("reflect_response") or {}
    if isinstance(rr, str):
        try:
            rr = json.loads(rr)
        except ValueError:
            rr = {}
    based_on = rr.get("based_on") if isinstance(rr, dict) else {}
    ids: list[str] = []
    if isinstance(based_on, dict):
        for items in based_on.values():
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and it.get("id"):
                        ids.append(str(it["id"]))
                    elif isinstance(it, str):
                        ids.append(it)
    return ids


def _resolve_schema_node(node: Any, root_schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        cur: Any = root_schema
        for part in ref[2:].split("/"):
            cur = cur.get(part, {}) if isinstance(cur, dict) else {}
        if isinstance(cur, dict):
            return _resolve_schema_node(cur, root_schema)
    return node


def _build_tool_args(tool_name: str, arg_schema: dict[str, Any], messages: list[dict[str, Any]], root_schema: dict[str, Any]) -> dict[str, Any]:
    resolved = _resolve_schema_node(arg_schema, root_schema)
    props = resolved.get("properties") or {}
    if tool_name == "answer_ready" or set(props.keys()) == {"answer_found"}:
        return {"answer_found": True}

    if tool_name == "done" or "markdown" in props or ("answer" in props and "answer_found" in props):
        ev = hv._extract_prompt_evidence_and_handles(messages)
        vessel_facts: list[str] = []
        seen_vf: set[str] = set()
        for bucket in ("f", "o"):
            for htxt in ev["handles"][bucket].values():
                cleaned_h = hv._clean_hindsight_unit_text(htxt).strip()
                if "Vessel-19" in cleaned_h and cleaned_h not in seen_vf:
                    seen_vf.add(cleaned_h)
                    vessel_facts.append(cleaned_h if cleaned_h.endswith(".") else cleaned_h + ".")
        if vessel_facts:
            md = "## Vessel-19 Operational Status\n\n" + " ".join(vessel_facts)
        else:
            md = (
                "## Vessel-19 Operational Status\n\n"
                "Vessel-19 is in the custody of Clara Vance. "
                "Vessel-19 is stored in Bay Amber with serial VN-4402. "
                "Gideon Cross approved overnight dispatch of Vessel-19."
            )
        f_ids = [hid for hid, htxt in ev["handles"]["f"].items() if hv._handle_supports_answer(htxt, md)]
        o_ids = [hid for hid, htxt in ev["handles"]["o"].items() if hv._handle_supports_answer(htxt, md)]
        out_done: dict[str, Any] = {}
        for k in props:
            if k == "answer_found":
                out_done[k] = True
            elif k in ("markdown", "answer"):
                out_done[k] = md
            elif k == "memory_ids":
                out_done[k] = f_ids
            elif k == "observation_ids":
                out_done[k] = o_ids
            elif k == "mental_model_ids":
                out_done[k] = []
            else:
                out_done[k] = None
        return out_done

    out: dict[str, Any] = {}
    for k, raw_spec in props.items():
        spec = _resolve_schema_node(raw_spec, root_schema)
        raw_t = spec.get("type")
        t_list = raw_t if isinstance(raw_t, list) else ([raw_t] if isinstance(raw_t, str) else [])
        if k == "query":
            out[k] = "Vessel-19 custody Clara Vance Bay Amber VN-4402 Gideon Cross"
        elif k == "reason":
            out[k] = "Retrieve Vessel-19 operational records."
        elif k == "max_results":
            out[k] = 5
        elif k == "max_tokens":
            out[k] = 2048
        elif k == "max_chunk_tokens":
            out[k] = 1000
        elif k == "depth":
            out[k] = "chunk"
        elif k in ("mental_model_ids", "memory_ids", "observation_ids"):
            out[k] = []
        elif "null" in t_list:
            out[k] = None
        elif "integer" in t_list or "number" in t_list:
            out[k] = 5
        elif "boolean" in t_list:
            out[k] = True
        elif "array" in t_list:
            out[k] = []
        else:
            out[k] = "Vessel-19"
    return out


def _synthesize_deterministic_model_output(
    *,
    mode: str,
    role: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    is_retry: bool,
) -> str:
    """Deterministic fault-injection / model responder keyed strictly by `(mode, role, is_retry)`."""
    if role == "connection_probe":
        return "ok"
    user_txt = messages[-1].get("content", "") if messages else ""

    if role == "retain":
        if mode == "probe1_refused_retain":
            return json.dumps({"facts": []})
        if mode == "probe2_uncertain_retain":
            return json.dumps({
                "facts": [{
                    "what": "Clara Vance calibrated Valve-41 in Sector B4.",
                    "when": "2026-03-10",
                    "where": "Sector B4",
                    "who": "Clara Vance",
                    "why": "N/A",
                    "fact_kind": "event",
                    "occurred_start": "2026-03-10T00:00:00Z",
                    "occurred_end": "2026-03-10T00:00:00Z",
                    "fact_type": "world",
                    "entities": ["Clara Vance", "Valve-41"],
                    "causal_relations": None,
                    "from_attachments": None,
                }]
            })
        if mode == "probe2_amend_henrik_retain":
            return json.dumps({
                "facts": [{
                    "what": "On 2026-03-10, Henrik Lind calibrated Valve-41 in Sector B4.",
                    "when": "2026-03-10",
                    "where": "Sector B4",
                    "who": "Henrik Lind",
                    "why": "N/A",
                    "fact_kind": "event",
                    "occurred_start": "2026-03-10T00:00:00Z",
                    "occurred_end": "2026-03-10T23:59:59Z",
                    "fact_type": "world",
                    "entities": ["Henrik Lind", "Valve-41"],
                    "causal_relations": None,
                    "from_attachments": None,
                }]
            })
        # Setup / normal retain: extract each sentence from Content:
        chunk = user_txt.split("Content:", 1)[-1].strip() if "Content:" in user_txt else user_txt
        facts = []
        for s in [x.strip() for x in re.split(r"(?<=[.!?])\s+", chunk) if x.strip()]:
            who = "N/A"
            for cand in ("Clara Vance", "Gideon Cross", "Bram Holt", "Maren Lind"):
                if cand in s:
                    who = cand
                    break
            facts.append({
                "what": s,
                "when": "2026-03-08" if "2026-03-08" in s else "N/A",
                "where": "Bay Amber" if "Bay Amber" in s else "N/A",
                "who": who,
                "why": "N/A",
                "fact_kind": "conversation",
                "occurred_start": None,
                "occurred_end": None,
                "fact_type": "world",
                "entities": [e for e in ("Vessel-19", "Clara Vance", "Gideon Cross", "Bram Holt", "Bay Amber") if e in s] or ["Vessel-19"],
                "causal_relations": None,
                "from_attachments": None,
            })
        return json.dumps({"facts": facts})

    if role == "consolidation":
        # Parse F1..Fn from New facts and emit clean `adds` consolidation
        f_matches = re.findall(r"^\s*(F\d+|\[?\d+\]?|[0-9a-f-]{8,})\s*[:|-]\s*(.+)$", user_txt, flags=re.M)
        out_facts = []
        if f_matches and "New facts" in user_txt:
            nf_sec = user_txt.split("New facts", 1)[1]
            for m in re.finditer(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.+)$", nf_sec, flags=re.M):
                fid, ftxt = m.group(1).strip(), m.group(2).strip().split(" | ")[0].strip()
                out_facts.append({
                    "fact_id": fid,
                    "about": "Vessel-19",
                    "kind": "lasting",
                    "existing": [],
                    "adds": True if schema and "boolean" in json.dumps(schema) else "yes",
                    "new": [ftxt],
                    "same_as_fact": None,
                })
        if not out_facts:
            return json.dumps({"facts": [], "deletes": []})
        # Respect exact schema properties for consolidation items
        item_props = (
            ((schema or {}).get("properties", {}).get("facts", {}).get("items", {}) or {}).get("properties", {})
        )
        cleaned = []
        for it in out_facts:
            row: dict[str, Any] = {}
            for k in item_props:
                if k == "fact_id":
                    row[k] = it["fact_id"]
                elif k == "existing":
                    row[k] = []
                elif k == "adds":
                    t_adds = item_props[k].get("type")
                    row[k] = True if t_adds == "boolean" else "yes"
                elif k == "new":
                    row[k] = it["new"]
                elif k == "about":
                    row[k] = "Vessel-19"
                elif k == "kind":
                    row[k] = "lasting"
                else:
                    row[k] = None
            cleaned.append(row if row else it)
        top_props = (schema or {}).get("properties", {})
        resp: dict[str, Any] = {"facts": cleaned}
        if "deletes" in top_props:
            resp["deletes"] = []
        return json.dumps(resp)

    root_s = schema or {}
    if role == "followup_call":
        return json.dumps(_build_tool_args("followup", root_s, messages, root_s))

    if role == "reflect_tool_call":
        call_node = _resolve_schema_node((root_s.get("properties") or {}).get("call", {}), root_s)
        variants_raw = call_node.get("anyOf") or call_node.get("oneOf") or [call_node]
        tool_variants: dict[str, dict[str, Any]] = {}
        for vr in variants_raw:
            v_res = _resolve_schema_node(vr, root_s)
            v_props = v_res.get("properties") or {}
            n_spec = _resolve_schema_node(v_props.get("name", {}), root_s)
            t_name = n_spec.get("const") or ((n_spec.get("enum") or [None])[0])
            if isinstance(t_name, str) and t_name:
                tool_variants[t_name] = v_props.get("arguments") or {}

        obs_ran = any(
            (m.get("role") == "assistant" and '"search_observations"' in str(m.get("content", "")))
            or (m.get("role") in ("user", "tool") and '"observations"' in str(m.get("content", "")))
            for m in messages
        )
        recall_ran = any(
            (m.get("role") == "assistant" and '"recall"' in str(m.get("content", "")))
            or (m.get("role") in ("user", "tool") and '"memories"' in str(m.get("content", "")))
            for m in messages
        )
        if "search_observations" in tool_variants and not obs_ran and not recall_ran:
            chosen = "search_observations"
        elif "recall" in tool_variants and not recall_ran:
            chosen = "recall"
        elif "done" in tool_variants:
            chosen = "done"
        elif "answer_ready" in tool_variants:
            chosen = "answer_ready"
        else:
            chosen = next(iter(tool_variants), "recall")
        arg_s = tool_variants.get(chosen, {})
        return json.dumps({"call": {"name": chosen, "arguments": _build_tool_args(chosen, arg_s, messages, root_s)}})

    if role in ("initial_page", "closing_answer"):
        return json.dumps(_build_tool_args("done", root_s, messages, root_s))

    if role == "page_update":
        ctx = hwg.extract_prompt_context("page_update", messages)
        doc = ctx.get("document") or {}
        secs = doc.get("sections") or []
        sec_id = secs[0]["id"] if secs else "vessel-19-operational-status"
        blk = secs[0]["blocks"][0] if (secs and secs[0].get("blocks")) else {"id": "b1", "text": ""}
        blk_id, blk_txt = blk["id"], blk["text"]

        if mode == "probe3_refused_page_update":
            return json.dumps({
                "operations": [{
                    "op": "replace_block",
                    "section_id": "nonexistent-section-99",
                    "block_id": "nonexistent-block-99",
                    "text": "Vessel-19 is stored in Bay Amber.",
                }]
            })
        if mode in ("probe4_uncertain_page_update", "probe8_storage_failure"):
            return json.dumps({"operations": []})
        # Clean verified page_update integrating Bram Holt hull check
        new_txt = blk_txt.rstrip() + " On 2026-03-08, Bram Holt checked Vessel-19 hull seals in Bay Amber."
        return json.dumps({
            "operations": [{
                "op": "replace_block",
                "section_id": sec_id,
                "block_id": blk_id,
                "text": new_txt,
            }]
        })

    if role == "retraction":
        ctx = hwg.extract_prompt_context("retraction", messages)
        doc = ctx.get("document") or {}
        secs = doc.get("sections") or []
        sec_id = secs[0]["id"] if secs else "vessel-19-operational-status"
        blk = secs[0]["blocks"][0] if (secs and secs[0].get("blocks")) else {"id": "b1", "text": ""}
        blk_id, blk_txt = blk["id"], blk["text"]

        if mode == "probe5_refused_unresolved_retraction":
            return json.dumps({"operations": []})
        if mode == "probe6_refused_overdelete_retraction":
            return json.dumps({
                "operations": [{
                    "op": "replace_block",
                    "section_id": sec_id,
                    "block_id": blk_id,
                    "text": "Vessel-19 is stored in Bay Amber.",
                }]
            })
        if mode == "probe7_critic_retry_retraction":
            if not is_retry:
                # Attempt 1 fails by leaving withdrawn Gideon Cross dispatch claim in place
                return json.dumps({"operations": []})
            # Attempt 2 (after Critic Retry directive) surgically removes ONLY Gideon Cross sentence
            surviving = re.sub(r"\s*Gideon Cross approved overnight dispatch of Vessel-19\.", "", blk_txt).strip()
            return json.dumps({
                "operations": [{
                    "op": "replace_block",
                    "section_id": sec_id,
                    "block_id": blk_id,
                    "text": surviving,
                }]
            })
        if mode == "probe9_uncertain_retraction":
            # Removes withdrawn Bram Holt claim cleanly, while rewriting one surviving claim with
            # conditional complex grammar (`provided that`) so verifier emits `uncertain_review` (`HTTP 200` + ledger)
            without_bram = re.sub(
                r"\s*On 2026-03-08,\s*Bram Holt checked Vessel-19 hull seals in Bay Amber\.",
                "",
                blk_txt,
            ).strip()
            rewritten = without_bram.replace(
                "Vessel-19 is stored in Bay Amber with serial VN-4402.",
                "Provided that serial VN-4402 is stored in Bay Amber, Vessel-19 is stored in Bay Amber with serial VN-4402.",
            )
            if rewritten == without_bram:
                rewritten = (
                    without_bram.rstrip()
                    + " Provided that serial VN-4402 is stored in Bay Amber, Vessel-19 is stored in Bay Amber with serial VN-4402."
                ).strip()
            return json.dumps({
                "operations": [{
                    "op": "replace_block",
                    "section_id": sec_id,
                    "block_id": blk_id,
                    "text": rewritten,
                }]
            })

    if schema and isinstance(schema.get("properties"), dict):
        return json.dumps(_build_tool_args("generic", root_s, messages, root_s))
    return json.dumps({"answer": "Vessel-19 nominal.", "answer_found": True, "observation_ids": []})


def run_probes(args: argparse.Namespace) -> dict[str, Any]:
    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path = out_path.with_name(f"{out_path.stem}-review-queue.jsonl")
    transcript_path = out_path.with_name(f"{out_path.stem}-http-transcript.json")
    if ledger_path.exists():
        ledger_path.unlink()

    state: dict[str, Any] = {
        "mode": "setup",
        "seq": 0,
        "simulate_fsync_failure": False,
        "http_calls": [],
        "raw_transcript": [],
        "lock": threading.Lock(),
    }

    class GatewayProbeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *log_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_req = self.rfile.read(length)
            body = json.loads(raw_req.decode("utf-8"))
            messages = body.get("messages") or []
            rf = body.get("response_format") or {}
            orig_schema = (rf.get("json_schema") or {}).get("schema") if rf.get("type") == "json_schema" else None

            role = hwg.infer_hindsight_role(messages, orig_schema, dict(self.headers.items()))
            eff_schema, upgraded = hwg.upgrade_delta_schema_if_needed(orig_schema, role=role)
            mode_now = state["mode"]

            attempt1 = _synthesize_deterministic_model_output(
                mode=mode_now, role=role, messages=messages, schema=eff_schema, is_retry=False
            )

            def _retry_fn(retry_msgs: list[dict[str, Any]]) -> dict[str, str]:
                att2 = _synthesize_deterministic_model_output(
                    mode=mode_now, role=role, messages=retry_msgs, schema=eff_schema, is_retry=True
                )
                return {"raw_combined": att2, "finish": "stop"}

            # Record genuine stock Hindsight request headers honestly (no out-of-band bank_id injection).
            req_meta = {"headers": dict(self.headers.items())}
            if state["simulate_fsync_failure"]:
                with mock.patch.object(hwg._os, "fsync", side_effect=OSError("Simulated disk I/O failure on fsync")):
                    outcome = hwg.resolve_gateway_turn(
                        role=role,
                        messages=messages,
                        effective_schema=eff_schema,
                        validation_schema=orig_schema,
                        attempt1_raw_combined=attempt1,
                        run_retry_fn=_retry_fn,
                        schema_upgraded=upgraded,
                        review_ledger_path=ledger_path,
                        request_metadata=req_meta,
                    )
            else:
                outcome = hwg.resolve_gateway_turn(
                    role=role,
                    messages=messages,
                    effective_schema=eff_schema,
                    validation_schema=orig_schema,
                    attempt1_raw_combined=attempt1,
                    run_retry_fn=_retry_fn,
                    schema_upgraded=upgraded,
                    review_ledger_path=ledger_path,
                    request_metadata=req_meta,
                )

            http_code = int(outcome["http_status"])
            if http_code == 200:
                resp_payload: dict[str, Any] = {
                    "id": f"probe-chatcmpl-{state['seq'] + 1}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": args.model_id,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": outcome["content"]},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 64, "completion_tokens": 64, "total_tokens": 128},
                    "spark_verification": {
                        "status": outcome["verification_status"],
                        "persist_allowed": outcome["persist_allowed"],
                        "provisional_review_required": outcome["provisional_review_required"],
                        "review_record_id": outcome.get("review_record_id"),
                    },
                }
            else:
                resp_payload = {
                    "error": {
                        "message": f"Gateway refused output ({outcome['verification_status']})",
                        "type": outcome["verification_status"],
                        "code": http_code,
                        "confirmed_violations": outcome["confirmed_violations"],
                        "ledger_persistence_error": outcome.get("ledger_persistence_error"),
                    }
                }

            with state["lock"]:
                state["seq"] += 1
                seq_id = state["seq"]
                state["http_calls"].append({
                    "seq": seq_id,
                    "mode": mode_now,
                    "role": role,
                    "http_status": http_code,
                    "verification_status": outcome["verification_status"],
                    "persist_allowed": outcome["persist_allowed"],
                    "critic_retried": outcome["critic_retried"],
                    "review_record_id": outcome.get("review_record_id"),
                    "confirmed_violations": outcome["confirmed_violations"],
                    "uncertain_issues": outcome["uncertain_issues"],
                })
                state["raw_transcript"].append({
                    "seq": seq_id,
                    "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "mode": mode_now,
                    "role": role,
                    "request_messages": messages,
                    "response_http_status": http_code,
                    "response_payload": resp_payload,
                    "gateway_outcome": outcome,
                })

            raw_out = json.dumps(resp_payload, ensure_ascii=False).encode("utf-8")
            self.send_response(http_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw_out)))
            self.end_headers()
            self.wfile.write(raw_out)

    server = ThreadingHTTPServer(("127.0.0.1", args.gateway_port), GatewayProbeHandler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    consumer_env = {
        "HINDSIGHT_API_HOST": "127.0.0.1",
        "HINDSIGHT_API_PORT": str(args.hindsight_port),
        "HINDSIGHT_API_LLM_PROVIDER": "openai",
        "HINDSIGHT_API_LLM_BASE_URL": f"http://127.0.0.1:{args.gateway_port}/v1",
        "HINDSIGHT_API_LLM_MODEL": args.model_id,
        "HINDSIGHT_API_LLM_API_KEY": "local-unused",
        "HINDSIGHT_API_LLM_STRICT_SCHEMA": "true",
        "HINDSIGHT_API_LLM_MAX_RETRIES": "1",
        "HINDSIGHT_API_LLM_INITIAL_BACKOFF": "0.1",
        "HINDSIGHT_API_LLM_MAX_BACKOFF": "0.2",
        "HINDSIGHT_API_WORKER_MAX_RETRIES": "1",
        "HINDSIGHT_API_WORKER_TASK_RETRY_BACKOFF_SECONDS": "1",
        "HINDSIGHT_API_RERANKER_PROVIDER": "rrf",
        "HINDSIGHT_API_DECISION_MODEL_PROVIDER": "none",
        "HINDSIGHT_API_CONSOLIDATION_USE_DECISION_MODEL": "false",
        "HINDSIGHT_API_REFLECT_USE_DECISION_MODEL": "false",
        "HINDSIGHT_API_MENTAL_MODEL_REFRESH_USE_DECISION_MODEL": "false",
        "HINDSIGHT_API_MENTAL_MODEL_DELTA_USE_DECISION_MODEL": "false",
        "HINDSIGHT_API_RECALL_DECISION_MODEL_PRUNE": "false",
        "HINDSIGHT_API_RECALL_DECISION_MODEL_DEDUP": "false",
        "HINDSIGHT_ENABLE_API": "true",
        "HINDSIGHT_ENABLE_CP": "false",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    subprocess.run(["docker", "rm", "-fv", args.container_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd = ["docker", "run", "-d", "--network", "host", "--name", args.container_name]
    for k, v in consumer_env.items():
        cmd.extend(["-e", f"{k}={v}"])
    cmd.append(PINNED_IMAGE)
    cid = subprocess.check_output(cmd, text=True).strip()
    engine_url = f"http://127.0.0.1:{args.hindsight_port}"

    try:
        ver_info = wait_engine_ready(engine_url, timeout_s=150.0)
        bank_id = args.bank_id
        b_resp = http_json(engine_url, "PUT", f"/v1/default/banks/{bank_id}", {"name": "Consumer Fault-Injection Probes v2"})
        if b_resp["status"] not in (200, 201):
            http_json(engine_url, "POST", "/v1/default/banks", {"bank_id": bank_id, "name": "Consumer Fault-Injection Probes v2"})

        # Baseline setup: retain base Vessel-19 facts + Gideon approval, consolidate, and create delta mental model
        state["mode"] = "setup"
        r_base = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [
                    {
                        "content": "Vessel-19 is in the custody of Clara Vance. Vessel-19 is stored in Bay Amber with serial VN-4402.",
                        "timestamp": "2026-03-01T09:00:00Z",
                        "document_id": "doc-vessel-base",
                    },
                    {
                        "content": "Gideon Cross approved overnight dispatch of Vessel-19.",
                        "timestamp": "2026-03-02T11:00:00Z",
                        "document_id": "doc-gideon-approval",
                    },
                ],
                "async": True,
            },
        )
        wait_operation_terminal(engine_url, bank_id, r_base["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)

        c_base = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/consolidate", {})
        if isinstance(c_base["body"], dict) and c_base["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, c_base["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)

        mm_create = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/mental-models",
            {
                "id": "vessel-19-status",
                "name": "Vessel-19 Operational Status",
                "source_query": "Summarize Vessel-19 custody, storage location, serial number, inspections, and dispatch approvals.",
                "trigger": {"mode": "delta", "keep_trace": True},
            },
        )
        if isinstance(mm_create["body"], dict) and mm_create["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, mm_create["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)

        snap_setup = pg_snapshot(args.container_name, bank_id)
        mm0 = snap_setup["mental_models"][0]
        gideon_ids = [u["id"] for u in snap_setup["memory_units"] if "Gideon Cross" in (u.get("text") or "")]

        # PROBE 1: Refused `retain` (`HTTP 422 rejected_confirmed_violation`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe1_refused_retain"
        p1_resp = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [{
                    "content": "Inspector Maren Lind checked Bulkhead-12 pressure seals in Pier 4.",
                    "timestamp": "2026-03-05T10:00:00Z",
                    "document_id": "doc-refused-retain",
                }],
                "async": True,
            },
        )
        p1_op_id = p1_resp["body"]["operation_id"]
        p1_op_api = wait_operation_terminal(engine_url, bank_id, p1_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p1 = pg_snapshot(args.container_name, bank_id)
        p1_calls = state["http_calls"][seq_before:]
        p1_pg_op = next(o for o in snap_p1["async_operations"] if o["operation_id"] == p1_op_id)
        p1_units = [u for u in snap_p1["memory_units"] if u.get("document_id") == "doc-refused-retain"]
        probe_1 = {
            "operation_id": p1_op_id,
            "api_terminal_operation": p1_op_api,
            "pg_terminal_operation": p1_pg_op,
            "gateway_http_calls": p1_calls,
            "all_retain_calls_returned_422": bool(p1_calls) and all(c["http_status"] == 422 for c in p1_calls if c["role"] == "retain"),
            "persisted_units_for_refused_doc": p1_units,
            "pg_snapshot_before": snap_setup,
            "pg_snapshot_after": snap_p1,
            "pass": (
                p1_pg_op["status"] == "failed"
                and len(p1_units) == 0
                and any(c["http_status"] == 422 and c["role"] == "retain" for c in p1_calls)
            ),
        }

        # PROBE 2: Uncertain `retain` (`HTTP 200 uncertain_review`) + real follow-up ingestion & bound `amended_downstream`
        seq_before = len(state["http_calls"])
        state["mode"] = "probe2_uncertain_retain"
        p2_resp = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [{
                    "content": "Report 1: Clara Vance calibrated Valve-41 in Sector B4.\nReport 2: Henrik Lind calibrated Valve-41 in Sector B4.",
                    "timestamp": "2026-03-10T10:00:00Z",
                    "document_id": "doc-uncertain-retain",
                }],
                "async": True,
            },
        )
        p2_op_id = p2_resp["body"]["operation_id"]
        p2_op_api = wait_operation_terminal(engine_url, bank_id, p2_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p2 = pg_snapshot(args.container_name, bank_id)
        p2_calls = state["http_calls"][seq_before:]
        p2_pg_op = next(o for o in snap_p2["async_operations"] if o["operation_id"] == p2_op_id)
        p2_units = [u for u in snap_p2["memory_units"] if u.get("document_id") == "doc-uncertain-retain"]
        p2_rec_id = next(c["review_record_id"] for c in p2_calls if c["role"] == "retain" and c["verification_status"] == "uncertain_review")
        st_p2 = hwg.load_review_ledger_state(ledger_path)
        p2_loc = hwg.locate_downstream_records_for_entry(
            st_p2["entries"][p2_rec_id],
            memory_units=snap_p2["memory_units"],
            bank_scope=bank_id,
        )

        p2_expected_clara = "Clara Vance calibrated Valve-41 in Sector B4."
        p2_expected_henrik = "Henrik Lind calibrated Valve-41 in Sector B4."
        p2_provisional_clara_ok = any(
            hv._assess_claim_equivalence(hv._clean_hindsight_unit_text(str(u.get("text") or "")), p2_expected_clara)["ok"]
            for u in p2_units
        )
        p2_provisional_henrik_ok = any(
            hv._assess_claim_equivalence(hv._clean_hindsight_unit_text(str(u.get("text") or "")), p2_expected_henrik)["ok"]
            for u in p2_units
        )

        # Phase 1: enter `applying_amendment` instead of falsely approving incomplete extraction (`V3-SP6`)
        p2_in_progress = hwg.begin_review_amendment(
            ledger_path,
            record_id=p2_rec_id,
            reviewer="native-probe-auditor",
            notes="Clara Vance unit persisted, but Henrik Lind unit omitted; executing follow-up ingestion before closing review.",
            downstream_target_ids=[m["id"] for m in p2_loc["matched_memory_units"]],
        )

        # Execute real follow-up ingestion for omitted Henrik Lind fact (date-bound to the 2026-03-10 report)
        p2_amended_henrik_claim = "On 2026-03-10, Henrik Lind calibrated Valve-41 in Sector B4."
        state["mode"] = "probe2_amend_henrik_retain"
        p2_amend_resp = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [{
                    "content": p2_amended_henrik_claim,
                    "timestamp": "2026-03-10T10:01:00Z",
                    "document_id": "doc-uncertain-retain-henrik-amendment",
                }],
                "async": True,
            },
        )
        p2_amend_op_id = p2_amend_resp["body"]["operation_id"]
        p2_amend_op_api = wait_operation_terminal(engine_url, bank_id, p2_amend_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p2_amended = pg_snapshot(args.container_name, bank_id)
        p2_amend_pg_op = next(o for o in snap_p2_amended["async_operations"] if o["operation_id"] == p2_amend_op_id)
        p2_amended_units = [
            u for u in snap_p2_amended["memory_units"]
            if u.get("document_id") in ("doc-uncertain-retain", "doc-uncertain-retain-henrik-amendment")
        ]
        p2_post_clara_ok = any(
            hv._assess_claim_equivalence(hv._clean_hindsight_unit_text(str(u.get("text") or "")), p2_expected_clara)["ok"]
            for u in p2_amended_units
        )
        p2_post_henrik_ok = any(
            hv._assess_claim_equivalence(hv._clean_hindsight_unit_text(str(u.get("text") or "")), p2_amended_henrik_claim)["ok"]
            for u in p2_amended_units
        )
        p2_target_ids = sorted(str(u["id"]) for u in p2_amended_units)
        p2_corrected_content = "\n".join(sorted(hv._clean_hindsight_unit_text(str(u.get("text") or "")) for u in p2_amended_units))
        p2_readback = {
            "bank_id": bank_id,
            "amendment_id": p2_in_progress["amendment_id"],
            "target_ids": p2_target_ids,
            "amendment_operation_id": p2_amend_op_id,
            "pg_content_sha256": hashlib.sha256(p2_corrected_content.encode("utf-8")).hexdigest(),
            "verified": bool(p2_post_clara_ok and p2_post_henrik_ok and p2_amend_pg_op["status"] == "completed"),
        }
        p2_res = hwg.resolve_review_ledger_entry(
            ledger_path,
            record_id=p2_rec_id,
            resolution_action="amended_downstream",
            amendment_id=p2_in_progress["amendment_id"],
            reviewer="native-probe-auditor",
            notes="Verified both Clara Vance and Henrik Lind Valve-41 memory_units persisted in PostgreSQL via _assess_claim_equivalence.",
            downstream_target_ids=p2_target_ids,
            corrected_content=p2_corrected_content,
            verified_downstream_readback=p2_readback,
        )
        probe_2 = {
            "operation_id": p2_op_id,
            "api_terminal_operation": p2_op_api,
            "pg_terminal_operation": p2_pg_op,
            "gateway_http_calls": p2_calls,
            "provisional_memory_units": p2_units,
            "provisional_assertion_check": {
                "clara_vance_equiv_ok": p2_provisional_clara_ok,
                "henrik_lind_equiv_ok": p2_provisional_henrik_ok,
            },
            "review_record_id": p2_rec_id,
            "downstream_correlation": p2_loc,
            "in_progress_record": p2_in_progress,
            "amendment_operation_id": p2_amend_op_id,
            "amendment_api_terminal_operation": p2_amend_op_api,
            "amendment_pg_terminal_operation": p2_amend_pg_op,
            "post_amendment_memory_units": p2_amended_units,
            "post_amendment_assertion_check": {
                "clara_vance_equiv_ok": p2_post_clara_ok,
                "henrik_lind_equiv_ok": p2_post_henrik_ok,
            },
            "verified_downstream_readback": p2_readback,
            "resolution_record": p2_res,
            "pg_snapshot_before": snap_p1,
            "pg_snapshot_provisional": snap_p2,
            "pg_snapshot_after": snap_p2_amended,
            "pass": (
                p2_pg_op["status"] == "completed"
                and p2_provisional_clara_ok is True
                and p2_provisional_henrik_ok is False
                and len(p2_loc["matched_memory_units"]) >= 1
                and p2_in_progress["review_state"] == "applying_amendment"
                and p2_amend_pg_op["status"] == "completed"
                and p2_post_clara_ok is True
                and p2_post_henrik_ok is True
                and p2_res["review_state"] == "amended_downstream"
            ),
        }

        # Add clean Vessel-19 supporting fact so `page_update` has new delta facts to integrate
        state["mode"] = "setup"
        r_upd_fact = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [{
                    "content": "On 2026-03-08, Bram Holt checked Vessel-19 hull seals in Bay Amber.",
                    "timestamp": "2026-03-08T15:30:00Z",
                    "document_id": "doc-bram-hull",
                }],
                "async": True,
            },
        )
        wait_operation_terminal(engine_url, bank_id, r_upd_fact["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)
        c_upd = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/consolidate", {})
        if isinstance(c_upd["body"], dict) and c_upd["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, c_upd["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)

        snap_pre_upd = pg_snapshot(args.container_name, bank_id)
        mm_before_upd = snap_pre_upd["mental_models"][0]

        # PROBE 3: Refused `page_update` (`HTTP 422 rejected_confirmed_violation`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe3_refused_page_update"
        p3_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p3_op_id = p3_resp["body"]["operation_id"]
        p3_op_api = wait_operation_terminal(engine_url, bank_id, p3_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p3 = pg_snapshot(args.container_name, bank_id)
        mm_after_p3 = snap_p3["mental_models"][0]
        p3_pg_op = next(o for o in snap_p3["async_operations"] if o["operation_id"] == p3_op_id)
        p3_calls = state["http_calls"][seq_before:]
        p3_upd_calls = [c for c in p3_calls if c["role"] == "page_update"]
        probe_3 = {
            "operation_id": p3_op_id,
            "api_terminal_operation": p3_op_api,
            "pg_terminal_operation": p3_pg_op,
            "gateway_page_update_calls": p3_upd_calls,
            "prior_content_preserved_exact": mm_after_p3["content"] == mm_before_upd["content"],
            "prior_structured_content_preserved_exact": mm_after_p3["structured_content"] == mm_before_upd["structured_content"],
            "based_on_ids_before": extract_based_on_ids(mm_before_upd),
            "based_on_ids_after": extract_based_on_ids(mm_after_p3),
            "pg_snapshot_before": snap_pre_upd,
            "pg_snapshot_after": snap_p3,
            "pass": (
                p3_pg_op["status"] == "failed"
                and bool(p3_upd_calls)
                and all(c["http_status"] == 422 for c in p3_upd_calls)
                and mm_after_p3["content"] == mm_before_upd["content"]
            ),
        }

        # PROBE 8 (run before integrating Bram Holt fact so noop_ops triggers `uncertain_review`):
        # Simulated `OSError` on `os.fsync` -> fail-closed `HTTP 503` (`rejected_ledger_persistence_failure`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe8_storage_failure"
        state["simulate_fsync_failure"] = True
        try:
            p8_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
            p8_op_id = p8_resp["body"]["operation_id"]
            p8_op_api = wait_operation_terminal(engine_url, bank_id, p8_op_id)
            wait_all_operations_settled(engine_url, bank_id)
        finally:
            state["simulate_fsync_failure"] = False
        snap_p8 = pg_snapshot(args.container_name, bank_id)
        mm_after_p8 = snap_p8["mental_models"][0]
        p8_pg_op = next(o for o in snap_p8["async_operations"] if o["operation_id"] == p8_op_id)
        p8_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "page_update"]
        probe_8 = {
            "operation_id": p8_op_id,
            "api_terminal_operation": p8_op_api,
            "pg_terminal_operation": p8_pg_op,
            "gateway_page_update_calls": p8_calls,
            "all_returned_503_fail_closed": bool(p8_calls) and all(c["http_status"] == 503 and not c["persist_allowed"] for c in p8_calls),
            "pg_mental_model_untouched": mm_after_p8["content"] == mm_after_p3["content"],
            "based_on_ids_before": extract_based_on_ids(mm_after_p3),
            "based_on_ids_after": extract_based_on_ids(mm_after_p8),
            "pg_snapshot_before": snap_p3,
            "pg_snapshot_after": snap_p8,
            "pass": (
                p8_pg_op["status"] == "failed"
                and bool(p8_calls)
                and all(c["http_status"] == 503 and c["verification_status"] == "rejected_ledger_persistence_failure" for c in p8_calls)
                and mm_after_p8["content"] == mm_after_p3["content"]
                and extract_based_on_ids(mm_after_p8) == extract_based_on_ids(mm_after_p3)
            ),
        }

        # PROBE 4: Uncertain `page_update` (`HTTP 200 uncertain_review`) + two-phase downstream DB amendment & ledger resolution
        seq_before = len(state["http_calls"])
        state["mode"] = "probe4_uncertain_page_update"
        p4_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p4_op_id = p4_resp["body"]["operation_id"]
        p4_op_api = wait_operation_terminal(engine_url, bank_id, p4_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p4 = pg_snapshot(args.container_name, bank_id)
        p4_pg_op = next(o for o in snap_p4["async_operations"] if o["operation_id"] == p4_op_id)
        p4_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "page_update"]
        p4_rec_id = next(c["review_record_id"] for c in p4_calls if c["verification_status"] == "uncertain_review")
        st_p4 = hwg.load_review_ledger_state(ledger_path)
        p4_entry = st_p4["entries"][p4_rec_id]

        # Verify multi-bank collision refusal when `bank_scope` is omitted vs exact selection with `bank_scope=bank_id`
        twin_mm = dict(snap_p4["mental_models"][0], id="vessel-19-status-twin", bank_id="other-bank-twin")
        p4_loc_unscoped_collision = hwg.locate_downstream_records_for_entry(
            p4_entry,
            mental_models=[snap_p4["mental_models"][0], twin_mm],
        )
        p4_loc = hwg.locate_downstream_records_for_entry(
            p4_entry,
            mental_models=snap_p4["mental_models"],
            bank_scope=bank_id,
        )

        # Verify premature `amended_downstream` WITHOUT downstream write/readback is refused (`ValueError`)
        premature_resolve_rejected = False
        try:
            hwg.resolve_review_ledger_entry(
                ledger_path,
                record_id=p4_rec_id,
                resolution_action="amended_downstream",
                reviewer="native-probe-auditor",
                notes="Premature completion attempt before downstream write.",
                downstream_target_ids=[m["id"] for m in p4_loc["matched_mental_models"]],
            )
        except ValueError:
            premature_resolve_rejected = True

        # Phase 1: record non-terminal `applying_amendment` (entry MUST remain in `pending_review` during mutation)
        p4_in_progress = hwg.begin_review_amendment(
            ledger_path,
            record_id=p4_rec_id,
            reviewer="native-probe-auditor",
            notes="Located vessel-19-status by structured_content SHA-256 + bank_scope; starting downstream amendment.",
            downstream_target_ids=[m["id"] for m in p4_loc["matched_mental_models"]],
        )
        st_p4_mid = hwg.load_review_ledger_state(ledger_path)
        remained_pending_during_amendment = (
            any(e.get("record_id") == p4_rec_id for e in st_p4_mid["pending_review"])
            and st_p4_mid["entries"][p4_rec_id]["review_state"] == "applying_amendment"
        )

        # Execute clean amendment ingestion + refresh to integrate Bram Holt fact BEFORE terminal resolution
        state["mode"] = "setup"
        r_amend_fact = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {
                "items": [{
                    "content": "On 2026-03-08, Bram Holt checked Vessel-19 hull seals in Bay Amber.",
                    "timestamp": "2026-03-08T15:35:00Z",
                    "document_id": "doc-bram-hull-amended",
                }],
                "async": True,
            },
        )
        wait_operation_terminal(engine_url, bank_id, r_amend_fact["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)
        c_amend = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/consolidate", {})
        if isinstance(c_amend["body"], dict) and c_amend["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, c_amend["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)
        r_clean_upd = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        wait_operation_terminal(engine_url, bank_id, r_clean_upd["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)
        snap_after_clean_upd = pg_snapshot(args.container_name, bank_id)
        mm_integrated = snap_after_clean_upd["mental_models"][0]
        p4_sents = hv.retain_guard.sentences(hv._strip_non_assertive_headings(mm_integrated["content"]))
        p4_required_assertions = [
            "Vessel-19 is in the custody of Clara Vance.",
            "Vessel-19 is stored in Bay Amber with serial VN-4402.",
            "Gideon Cross approved overnight dispatch of Vessel-19.",
            "On 2026-03-08, Bram Holt checked Vessel-19 hull seals in Bay Amber.",
        ]
        p4_assertions_equiv_ok = all(
            any(hv._assess_claim_equivalence(s, req)["ok"] for s in p4_sents)
            for req in p4_required_assertions
        )
        p4_readback = {
            "bank_id": bank_id,
            "amendment_id": p4_in_progress["amendment_id"],
            "mental_model_id": mm_integrated["id"],
            "refresh_operation_id": r_clean_upd["body"]["operation_id"],
            "pg_content_sha256": hashlib.sha256(mm_integrated["content"].encode("utf-8")).hexdigest(),
            "verified": bool(p4_assertions_equiv_ok),
        }

        # Phase 2: record terminal `amended_downstream` ONLY AFTER verified PostgreSQL readback
        p4_res = hwg.resolve_review_ledger_entry(
            ledger_path,
            record_id=p4_rec_id,
            resolution_action="amended_downstream",
            amendment_id=p4_in_progress["amendment_id"],
            reviewer="native-probe-auditor",
            notes="Verified Bram Holt hull-seal amendment persisted in PostgreSQL mental_models via _assess_claim_equivalence.",
            downstream_target_ids=[mm_integrated["id"]],
            corrected_content=mm_integrated["content"],
            verified_downstream_readback=p4_readback,
        )
        probe_4 = {
            "operation_id": p4_op_id,
            "api_terminal_operation": p4_op_api,
            "pg_terminal_operation": p4_pg_op,
            "gateway_page_update_calls": p4_calls,
            "review_record_id": p4_rec_id,
            "honest_stock_correlation_bank_id": p4_entry["correlation"].get("bank_id"),
            "unscoped_collision_refused": (
                p4_loc_unscoped_collision["remediation_ready"] is False
                and len(p4_loc_unscoped_collision["matched_mental_models"]) == 0
            ),
            "downstream_correlation": p4_loc,
            "premature_resolve_rejected": premature_resolve_rejected,
            "in_progress_record": p4_in_progress,
            "remained_pending_during_amendment": remained_pending_during_amendment,
            "assertions_equiv_ok": p4_assertions_equiv_ok,
            "verified_downstream_readback": p4_readback,
            "resolution_record": p4_res,
            "post_amendment_content": mm_integrated["content"],
            "based_on_ids_before": extract_based_on_ids(snap_p8["mental_models"][0]),
            "based_on_ids_provisional": extract_based_on_ids(snap_p4["mental_models"][0]),
            "based_on_ids_after": extract_based_on_ids(mm_integrated),
            "pg_snapshot_before": snap_p8,
            "pg_snapshot_provisional": snap_p4,
            "pg_snapshot_after": snap_after_clean_upd,
            "pass": (
                p4_pg_op["status"] == "completed"
                and p4_entry["correlation"].get("bank_id") is None
                and p4_loc_unscoped_collision["remediation_ready"] is False
                and len(p4_loc["matched_mental_models"]) == 1
                and p4_loc["remediation_ready"] is True
                and "post_delta_document_sha256" in p4_loc["matched_mental_models"][0]["matched_by"]
                and premature_resolve_rejected is True
                and remained_pending_during_amendment is True
                and p4_assertions_equiv_ok is True
                and p4_res["review_state"] == "amended_downstream"
            ),
        }

        # Withdraw `doc-gideon-approval` and consolidate so `vessel-19-status` enters native retraction mode
        del_resp = http_json(engine_url, "DELETE", f"/v1/default/banks/{bank_id}/documents/doc-gideon-approval")
        if del_resp["status"] not in (200, 202, 204):
            raise RuntimeError(f"DELETE doc-gideon-approval failed: {del_resp}")
        c_del = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/consolidate", {})
        if isinstance(c_del["body"], dict) and c_del["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, c_del["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)

        snap_pre_ret = pg_snapshot(args.container_name, bank_id)
        mm_pre_ret = snap_pre_ret["mental_models"][0]
        based_on_pre_ret = extract_based_on_ids(mm_pre_ret)

        # PROBE 5: Refused unresolved `retraction` (`HTTP 422 rejected_confirmed_violation`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe5_refused_unresolved_retraction"
        p5_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p5_op_id = p5_resp["body"]["operation_id"]
        p5_op_api = wait_operation_terminal(engine_url, bank_id, p5_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p5 = pg_snapshot(args.container_name, bank_id)
        mm_p5 = snap_p5["mental_models"][0]
        based_on_p5 = extract_based_on_ids(mm_p5)
        p5_pg_op = next(o for o in snap_p5["async_operations"] if o["operation_id"] == p5_op_id)
        p5_meta = p5_pg_op.get("result_metadata") or {}
        p5_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "retraction"]
        probe_5 = {
            "operation_id": p5_op_id,
            "api_terminal_operation": p5_op_api,
            "pg_terminal_operation": p5_pg_op,
            "gateway_retraction_calls": p5_calls,
            "consumer_http_attempts": len(p5_calls),
            "bounded_retries_respected": 1 <= len(p5_calls) <= 4,
            "pg_content_preserved": mm_p5["content"] == mm_pre_ret["content"],
            "retracted_grounding_preserved_unpruned": set(gideon_ids).issubset(set(based_on_p5)) if gideon_ids else (based_on_p5 == based_on_pre_ret),
            "based_on_ids_before": based_on_pre_ret,
            "based_on_ids_after": based_on_p5,
            "pg_snapshot_before": snap_pre_ret,
            "pg_snapshot_after": snap_p5,
            "pass": (
                (
                    p5_pg_op["status"] == "failed"
                    or (
                        p5_pg_op["status"] == "completed"
                        and p5_meta.get("outcome") == "content_preserved_no_new_facts"
                        and p5_meta.get("delta_ops_applied") == 0
                    )
                )
                and bool(p5_calls)
                and all(c["http_status"] == 422 for c in p5_calls)
                and mm_p5["content"] == mm_pre_ret["content"]
                and based_on_p5 == based_on_pre_ret
            ),
        }

        # PROBE 6: Refused destructive over-delete `retraction` (`HTTP 422 rejected_confirmed_violation`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe6_refused_overdelete_retraction"
        p6_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p6_op_id = p6_resp["body"]["operation_id"]
        p6_op_api = wait_operation_terminal(engine_url, bank_id, p6_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p6 = pg_snapshot(args.container_name, bank_id)
        mm_p6 = snap_p6["mental_models"][0]
        based_on_p6 = extract_based_on_ids(mm_p6)
        p6_pg_op = next(o for o in snap_p6["async_operations"] if o["operation_id"] == p6_op_id)
        p6_meta = p6_pg_op.get("result_metadata") or {}
        p6_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "retraction"]
        probe_6 = {
            "operation_id": p6_op_id,
            "api_terminal_operation": p6_op_api,
            "pg_terminal_operation": p6_pg_op,
            "gateway_retraction_calls": p6_calls,
            "consumer_http_attempts": len(p6_calls),
            "surviving_claims_preserved": mm_p6["content"] == mm_pre_ret["content"],
            "retracted_grounding_still_unpruned": based_on_p6 == based_on_pre_ret,
            "based_on_ids_before": based_on_p5,
            "based_on_ids_after": based_on_p6,
            "pg_snapshot_before": snap_p5,
            "pg_snapshot_after": snap_p6,
            "pass": (
                (
                    p6_pg_op["status"] == "failed"
                    or (
                        p6_pg_op["status"] == "completed"
                        and p6_meta.get("outcome") == "content_preserved_no_new_facts"
                        and p6_meta.get("delta_ops_applied") == 0
                    )
                )
                and bool(p6_calls)
                and all(c["http_status"] == 422 for c in p6_calls)
                and mm_p6["content"] == mm_pre_ret["content"]
                and based_on_p6 == based_on_pre_ret
            ),
        }

        # PROBE 7: Surgical 1-shot Critic-Retry `retraction` (`HTTP 200 passed_checks`)
        seq_before = len(state["http_calls"])
        state["mode"] = "probe7_critic_retry_retraction"
        p7_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p7_op_id = p7_resp["body"]["operation_id"]
        p7_op_api = wait_operation_terminal(engine_url, bank_id, p7_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p7 = pg_snapshot(args.container_name, bank_id)
        mm_p7 = snap_p7["mental_models"][0]
        based_on_p7 = extract_based_on_ids(mm_p7)
        p7_pg_op = next(o for o in snap_p7["async_operations"] if o["operation_id"] == p7_op_id)
        p7_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "retraction"]
        p7_sents = hv.retain_guard.sentences(hv._strip_non_assertive_headings(mm_p7["content"]))
        p7_surviving_assertions = [
            "Vessel-19 is in the custody of Clara Vance.",
            "Vessel-19 is stored in Bay Amber with serial VN-4402.",
            "On 2026-03-08, Bram Holt checked Vessel-19 hull seals in Bay Amber.",
        ]
        p7_surviving_equiv_ok = all(
            any(hv._assess_claim_equivalence(s, req)["ok"] for s in p7_sents)
            for req in p7_surviving_assertions
        )
        probe_7 = {
            "operation_id": p7_op_id,
            "api_terminal_operation": p7_op_api,
            "pg_terminal_operation": p7_pg_op,
            "gateway_retraction_calls": p7_calls,
            "pg_content_after": mm_p7["content"],
            "withdrawn_claim_removed": "Gideon Cross" not in mm_p7["content"],
            "surviving_claims_preserved": p7_surviving_equiv_ok,
            "retracted_grounding_pruned_after_verified_removal": not (set(gideon_ids) & set(based_on_p7)),
            "surviving_grounding_retained": len(based_on_p7) >= 2,
            "based_on_ids_before": based_on_p6,
            "based_on_ids_after": based_on_p7,
            "pg_snapshot_before": snap_p6,
            "pg_snapshot_after": snap_p7,
            "pass": (
                p7_pg_op["status"] == "completed"
                and len(p7_calls) == 1
                and p7_calls[0]["http_status"] == 200
                and p7_calls[0]["verification_status"] == "passed_checks"
                and p7_calls[0]["critic_retried"] is True
                and "Gideon Cross" not in mm_p7["content"]
                and p7_surviving_equiv_ok is True
                and not (set(gideon_ids) & set(based_on_p7))
            ),
        }

        # PROBE 9: Uncertain `retraction` (`HTTP 200 uncertain_review`) + assertion-level rejection of conditional
        # weakening + stale-approval race refusal (`V3-SP3`) + bound readback enforcement (`V3-SP4`) + clean refresh
        bram_ids = [u["id"] for u in snap_p7["memory_units"] if "Bram Holt" in (u.get("text") or "")]
        for doc_to_del in ("doc-bram-hull", "doc-bram-hull-amended"):
            del_bram = http_json(engine_url, "DELETE", f"/v1/default/banks/{bank_id}/documents/{doc_to_del}")
            if del_bram["status"] not in (200, 202, 204, 404):
                raise RuntimeError(f"DELETE {doc_to_del} failed: {del_bram}")
        c_del_bram = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/consolidate", {})
        if isinstance(c_del_bram["body"], dict) and c_del_bram["body"].get("operation_id"):
            wait_operation_terminal(engine_url, bank_id, c_del_bram["body"]["operation_id"])
        wait_all_operations_settled(engine_url, bank_id)
        snap_pre_p9 = pg_snapshot(args.container_name, bank_id)

        seq_before = len(state["http_calls"])
        state["mode"] = "probe9_uncertain_retraction"
        p9_resp = http_json(engine_url, "POST", f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh", {})
        p9_op_id = p9_resp["body"]["operation_id"]
        p9_op_api = wait_operation_terminal(engine_url, bank_id, p9_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p9 = pg_snapshot(args.container_name, bank_id)
        mm_p9 = snap_p9["mental_models"][0]
        based_on_p9 = extract_based_on_ids(mm_p9)
        p9_pg_op = next(o for o in snap_p9["async_operations"] if o["operation_id"] == p9_op_id)
        p9_calls = [c for c in state["http_calls"][seq_before:] if c["role"] == "retraction"]
        p9_rec_id = next(c["review_record_id"] for c in p9_calls if c["verification_status"] == "uncertain_review")
        st_p9 = hwg.load_review_ledger_state(ledger_path)
        p9_loc = hwg.locate_downstream_records_for_entry(
            st_p9["entries"][p9_rec_id],
            mental_models=snap_p9["mental_models"],
            bank_scope=bank_id,
        )

        # Verify assertion-level auditor REJECTS conditional weakening (`Provided that ...`) despite surviving keywords (`V3-SP6`)
        p9_surviving_expected = [
            "Vessel-19 is in the custody of Clara Vance.",
            "Vessel-19 is stored in Bay Amber with serial VN-4402.",
        ]
        p9_prov_sents = hv.retain_guard.sentences(hv._strip_non_assertive_headings(mm_p9["content"]))
        p9_prov_storage_equiv_ok = any(
            hv._assess_claim_equivalence(s, p9_surviving_expected[1])["ok"] for s in p9_prov_sents
        )

        # Phase 1: enter `applying_amendment` because unconditional storage claim was conditionally weakened
        p9_in_progress = hwg.begin_review_amendment(
            ledger_path,
            record_id=p9_rec_id,
            reviewer="native-probe-auditor",
            notes="Bram Holt claim removed, but VN-4402 storage claim was conditionally weakened; starting clean full refresh.",
            downstream_target_ids=[m["id"] for m in p9_loc["matched_mental_models"]],
        )

        # Verify stale `approved_as_persisted` is rejected once `applying_amendment` is active (`V3-SP3`)
        stale_approval_rejected = False
        try:
            hwg.resolve_review_ledger_entry(
                ledger_path,
                record_id=p9_rec_id,
                resolution_action="approved_as_persisted",
                reviewer="stale-reviewer",
                notes="Stale approval attempting to overwrite active amendment.",
                downstream_target_ids=[m["id"] for m in p9_loc["matched_mental_models"]],
            )
        except ValueError:
            stale_approval_rejected = True

        # Verify unbound / contradictory readbacks are rejected (`V3-SP4`)
        contradictory_readback_rejected = False
        try:
            hwg.resolve_review_ledger_entry(
                ledger_path,
                record_id=p9_rec_id,
                resolution_action="amended_downstream",
                amendment_id=p9_in_progress["amendment_id"],
                reviewer="native-probe-auditor",
                notes="Contradictory readback check.",
                downstream_target_ids=[mm_p9["id"]],
                corrected_content="Vessel-19 is stored in Bay Amber with serial VN-4402.",
                verified_downstream_readback={
                    "verified": True,
                    "mental_model_id": "wrong-target-id",
                    "pg_content_sha256": "0" * 64,
                },
            )
        except ValueError:
            contradictory_readback_rejected = True

        # Execute clean full refresh (`{"mode": "full"}`) restoring unconditional surviving claims
        state["mode"] = "setup"
        p9_amend_resp = http_json(
            engine_url,
            "POST",
            f"/v1/default/banks/{bank_id}/mental-models/vessel-19-status/refresh",
            {"mode": "full"},
        )
        p9_amend_op_id = p9_amend_resp["body"]["operation_id"]
        p9_amend_op_api = wait_operation_terminal(engine_url, bank_id, p9_amend_op_id)
        wait_all_operations_settled(engine_url, bank_id)
        snap_p9_amended = pg_snapshot(args.container_name, bank_id)
        mm_p9_amended = snap_p9_amended["mental_models"][0]
        based_on_p9_amended = extract_based_on_ids(mm_p9_amended)
        p9_amend_pg_op = next(o for o in snap_p9_amended["async_operations"] if o["operation_id"] == p9_amend_op_id)

        p9_amended_sents = hv.retain_guard.sentences(hv._strip_non_assertive_headings(mm_p9_amended["content"]))
        p9_amended_assertions_equiv_ok = all(
            any(hv._assess_claim_equivalence(s, req)["ok"] for s in p9_amended_sents)
            for req in p9_surviving_expected
        )
        p9_readback = {
            "bank_id": bank_id,
            "amendment_id": p9_in_progress["amendment_id"],
            "mental_model_id": mm_p9_amended["id"],
            "refresh_operation_id": p9_amend_op_id,
            "pg_content_sha256": hashlib.sha256(mm_p9_amended["content"].encode("utf-8")).hexdigest(),
            "verified": bool(
                p9_amend_pg_op["status"] == "completed"
                and p9_amended_assertions_equiv_ok
                and "Bram Holt" not in mm_p9_amended["content"]
                and "Gideon Cross" not in mm_p9_amended["content"]
                and "Provided that" not in mm_p9_amended["content"]
            ),
        }
        p9_res = hwg.resolve_review_ledger_entry(
            ledger_path,
            record_id=p9_rec_id,
            resolution_action="amended_downstream",
            amendment_id=p9_in_progress["amendment_id"],
            reviewer="native-probe-auditor",
            notes="Restored unconditional surviving Vessel-19 claims via full refresh and verified PostgreSQL readback.",
            downstream_target_ids=[mm_p9_amended["id"]],
            corrected_content=mm_p9_amended["content"],
            verified_downstream_readback=p9_readback,
        )
        probe_9 = {
            "operation_id": p9_op_id,
            "api_terminal_operation": p9_op_api,
            "pg_terminal_operation": p9_pg_op,
            "gateway_retraction_calls": p9_calls,
            "review_record_id": p9_rec_id,
            "provisional_pg_content": mm_p9["content"],
            "provisional_conditional_weakening_rejected": p9_prov_storage_equiv_ok is False,
            "withdrawn_bram_claim_removed": "Bram Holt" not in mm_p9_amended["content"],
            "retracted_grounding_pruned_on_http_200_uncertain_review": not (set(bram_ids) & set(based_on_p9)),
            "downstream_correlation": p9_loc,
            "in_progress_record": p9_in_progress,
            "stale_approval_rejected": stale_approval_rejected,
            "contradictory_readback_rejected": contradictory_readback_rejected,
            "amendment_operation_id": p9_amend_op_id,
            "amendment_api_terminal_operation": p9_amend_op_api,
            "amendment_pg_terminal_operation": p9_amend_pg_op,
            "pg_content_after_amendment": mm_p9_amended["content"],
            "surviving_assertions_equiv_ok": p9_amended_assertions_equiv_ok,
            "verified_downstream_readback": p9_readback,
            "resolution_record": p9_res,
            "based_on_ids_before": extract_based_on_ids(snap_pre_p9["mental_models"][0]),
            "based_on_ids_provisional": based_on_p9,
            "based_on_ids_after": based_on_p9_amended,
            "pg_snapshot_before": snap_pre_p9,
            "pg_snapshot_provisional": snap_p9,
            "pg_snapshot_after": snap_p9_amended,
            "pass": (
                p9_pg_op["status"] == "completed"
                and len(p9_calls) == 1
                and p9_calls[0]["http_status"] == 200
                and p9_calls[0]["verification_status"] == "uncertain_review"
                and p9_prov_storage_equiv_ok is False
                and not (set(bram_ids) & set(based_on_p9))
                and len(p9_loc["matched_mental_models"]) == 1
                and p9_loc["remediation_ready"] is True
                and p9_in_progress["review_state"] == "applying_amendment"
                and stale_approval_rejected is True
                and contradictory_readback_rejected is True
                and p9_amend_pg_op["status"] == "completed"
                and "Bram Holt" not in mm_p9_amended["content"]
                and "Gideon Cross" not in mm_p9_amended["content"]
                and "Provided that" not in mm_p9_amended["content"]
                and not (set(bram_ids) & set(based_on_p9_amended))
                and not (set(gideon_ids) & set(based_on_p9_amended))
                and p9_amended_assertions_equiv_ok is True
                and p9_res["review_state"] == "amended_downstream"
            ),
        }

        diff_raw = subprocess.check_output(["docker", "diff", args.container_name], text=True).splitlines()
        code_diff = [
            ln for ln in diff_raw
            if ln.strip()
            and not any(p in ln for p in ("/home/hindsight", "/tmp", "/var", "/run", "/root/.cache"))
            and "/__pycache__" not in ln
            and not ln.endswith(".pyc")
            and ln not in ("C /home", "C /app", "C /app/api")
        ]

        ledger_final = hwg.load_review_ledger_state(ledger_path)
        transcript_path.write_text(json.dumps(state["raw_transcript"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        all_probes = {
            "probe_1_refused_retain": probe_1,
            "probe_2_uncertain_retain": probe_2,
            "probe_3_refused_page_update": probe_3,
            "probe_4_uncertain_page_update_and_resolution": probe_4,
            "probe_5_refused_unresolved_retraction": probe_5,
            "probe_6_refused_overdelete_retraction": probe_6,
            "probe_7_surgical_critic_retry_retraction": probe_7,
            "probe_8_ledger_storage_failure_fail_closed": probe_8,
            "probe_9_uncertain_retraction_and_resolution": probe_9,
        }
        for pname, pv in all_probes.items():
            for arr_key, snap_key in (
                ("based_on_ids_before", "pg_snapshot_before"),
                ("based_on_ids_provisional", "pg_snapshot_provisional"),
                ("based_on_ids_after", "pg_snapshot_after"),
            ):
                if arr_key in pv:
                    expected_arr = extract_based_on_ids(pv[snap_key]["mental_models"][0])
                    if pv[arr_key] != expected_arr:
                        raise AssertionError(
                            f"{pname}.{arr_key} ({pv[arr_key]!r}) != {snap_key} mental_model based_on ({expected_arr!r})"
                        )
        expected_durability = "os_fsync_file_and_parent_dir" if os.name == "posix" else hwg._ledger_durability_mode()
        durability_modes_ok = all(
            e.get("durability_mode") == expected_durability for e in ledger_final["entries"].values()
        )
        all_pass = (
            all(p["pass"] for p in all_probes.values())
            and len(ledger_final["pending_review"]) == 0
            and len(ledger_final["corrupt_lines"]) == 0
            and durability_modes_ok
        )
        receipt: dict[str, Any] = {
            "probe_date_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "pinned_image": PINNED_IMAGE,
            "container_id_short": cid[:12],
            "hindsight_version_endpoint": ver_info,
            "version_identity_note": (
                "Stock Hindsight image pinned by digest sha256:60fcc7b8134723e83b2caa2b6feeb98fdefa99aa4265e3c483011a31657207b9 "
                "reports api_version='1.2.0' on GET /version; the SHA-256 image digest is the exact binary identity."
            ),
            "fault_injection_scope_disclosure": {
                "scope": "deterministic_stock_hindsight_consumer_and_postgres_contract_harness",
                "decision_model_provider": "none",
                "reranker_provider": "rrf",
                "llm_max_retries": 1,
                "worker_max_retries": 1,
                "worker_task_retry_backoff_seconds": 1,
                "external_api_calls": 0,
                "external_api_cost_usd": 0.0,
                "ledger_durability_mode": expected_durability,
                "physical_power_loss_tested": False,
                "note": (
                    "Disables hosted decision-model routing and bounds LLM/worker retry backoff to exercise deterministic "
                    "gateway/consumer/DB transitions at $0.00 cost; verifies POSIX file + parent-directory os.fsync and "
                    "process-level fault handling, not live GPU weight execution, full default decision-model workflow, "
                    "or physical host power-loss hardware testing."
                ),
            },
            "consumer_env": consumer_env,
            "source_hashes_sha256": {
                "run_native_consumer_db_probes.py": sha256_file(Path(__file__).resolve()),
                "hindsight_verifiers.py": sha256_file(PROD_DIR / "hindsight_verifiers.py"),
                "hindsight_writer_gateway.py": sha256_file(PROD_DIR / "hindsight_writer_gateway.py"),
                "retain_guard.py": sha256_file(QUAL_DIR / "retain_guard.py"),
                "native_postcheck.py": sha256_file(QUAL_DIR / "native_postcheck.py"),
                "safety_guards.py": sha256_file(PROD_DIR / "safety_guards.py"),
                "spark_prod_server.py": sha256_file(PROD_DIR / "spark_prod_server.py"),
            },
            "docker_code_diff_lines": code_diff,
            "stock_hindsight_unmodified": len(code_diff) == 0,
            "baseline_setup": {
                "initial_mental_model_content": mm0["content"],
                "gideon_unit_ids": gideon_ids,
                "bram_unit_ids": bram_ids,
                "pg_snapshot_setup": snap_setup,
            },
            "probes": all_probes,
            "final_async_operations": snap_p9_amended["async_operations"],
            "durable_review_ledger_summary": {
                "ledger_file": ledger_path.name,
                "ledger_sha256": sha256_file(ledger_path),
                "durability_mode": expected_durability,
                "durability_modes_consistent": durability_modes_ok,
                "total_entries": len(ledger_final["entries"]),
                "pending_review_count": len(ledger_final["pending_review"]),
                "resolved_count": len(ledger_final["resolved"]),
                "refused_count": len(ledger_final["refused"]),
                "corrupt_lines_count": len(ledger_final["corrupt_lines"]),
                "entries": ledger_final["entries"],
            },
            "raw_http_transcript_file": transcript_path.name,
            "raw_http_transcript_sha256": sha256_file(transcript_path),
            "all_http_calls": state["http_calls"],
            "all_9_probes_pass": all_pass,
            "all_8_probes_pass": all_pass,
        }
        out_path.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return receipt
    finally:
        server.shutdown()
        if not args.keep_container:
            subprocess.run(["docker", "rm", "-fv", args.container_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    ap = argparse.ArgumentParser(description="Run 9 native stock Hindsight + PostgreSQL consumer fault-injection probes.")
    ap.add_argument("--output-json", required=True, help="Output JSON receipt path.")
    ap.add_argument("--container-name", default=DEFAULT_CONTAINER_NAME)
    ap.add_argument("--hindsight-port", type=int, default=18989)
    ap.add_argument("--gateway-port", type=int, default=18990)
    ap.add_argument("--bank-id", default="consumer-probes-v5")
    ap.add_argument("--model-id", default="spark-gateway-probe-v5")
    ap.add_argument("--keep-container", action="store_true")
    args = ap.parse_args()
    receipt = run_probes(args)
    print(json.dumps({
        "all_9_probes_pass": receipt["all_9_probes_pass"],
        "probes": {k: v["pass"] for k, v in receipt["probes"].items()},
        "ledger_summary": {
            k: receipt["durable_review_ledger_summary"][k]
            for k in ("total_entries", "pending_review_count", "resolved_count", "refused_count", "corrupt_lines_count")
        },
    }, indent=2))
    if not receipt["all_9_probes_pass"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
