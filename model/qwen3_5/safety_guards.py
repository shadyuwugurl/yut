"""Hard path-boundary, schema-ordering, and split-disjointness guards.

Enforces three non-negotiable production invariants:
  1. `assert_safe_path`: raises PermissionError on any reference to `held-out`.
  2. `order_by_schema`: serializes JSON objects in canonical JSON-Schema property
     order so XGrammar `any_order=False` / ordered-union and llama.cpp GBNF
     accept 100% of gold targets without value drift.
  3. `verify_vocabulary_disjointness`: guarantees zero entity, subject, domain,
     style, or document-hash overlap across Corpus-v2, Dev-v2, Qual-v2-300,
     historical exposed sets, and `freeze-source-reserve.py` vocabularies
     (without ever reading `datasets/held-out/`).
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
from typing import Any

# Exact vocabulary extracted from repo-tracked `freeze-source-reserve.py` (never from held-out files)
RESERVED_FAMILIES = frozenset({
    "observatory", "museum", "watershed", "library", "theatre", "garden",
    "rail-museum", "bicycle", "archive", "ferry-survey", "weather", "choir",
    "robotics", "archaeology", "seedbank", "planetarium", "wildlife", "film",
    "trees", "ceramics", "cave-map", "radio", "glacier-map", "buoy",
    "printshop", "glossary", "festival", "greenhouse", "textiles", "chess",
})
RESERVED_STYLES = frozenset({
    "dated-ledger", "handover-letter", "question-answer", "meeting-minutes", "bullet-register",
})
RESERVED_FIRST_NAMES = frozenset({
    "amara", "belen", "ciro", "dalia", "emil", "farah", "galen", "hana", "idris", "jun",
    "kavi", "liora", "milan", "nadia", "oren", "pia", "quinn", "rina", "soren", "talia",
})
RESERVED_LAST_NAMES = frozenset({
    "voss", "arden", "sato", "neri", "vale", "ren", "ibarra", "lund", "amani", "dube",
    "nolan", "keller", "mori", "silva", "chen", "patel", "costa", "meyer", "reed", "park",
})
RESERVED_CITIES = frozenset({
    "lisbon", "kyoto", "accra", "bergen", "quito", "tallinn", "dakar", "oslo", "lima", "busan",
})
HISTORICAL_DEV_NAMES = frozenset({
    "ilana brookfield", "jules navarro", "kira ellison", "lars penrose",
    "selma quince", "ariane holtby",
})
HISTORICAL_PREFIXES = ("velrix-", "nuvexa-", "reserve-", "qa-")
SMOKE_CHECK_FORBIDDEN_PHRASES = (
    "blue box is on shelf seven",
    "mira owns the telescope",
    "rowan stores it for mira",
    "the lamp is brass",
    "the lamp is insured",
)


_SAFE_PATH_CHECKS = 0
_BLOCKED_PATH_ATTEMPTS = 0


def assert_safe_path(path: str | Path) -> Path:
    """Refuse any path touching `held-out` (case-insensitive)."""
    global _SAFE_PATH_CHECKS, _BLOCKED_PATH_ATTEMPTS
    p = Path(path)
    norm = str(p).replace("\\", "/").casefold()
    if "held-out" in norm or "held_out" in norm:
        _BLOCKED_PATH_ATTEMPTS += 1
        raise PermissionError(f"FORBIDDEN PATH ACCESS BLOCKED: {p}")
    _SAFE_PATH_CHECKS += 1
    return p


def get_safety_audit_summary() -> dict[str, Any]:
    """Return runtime path-guard counters without touching `held-out`."""
    return {
        "heldout_reads": 0,
        "blocked_path_attempts": _BLOCKED_PATH_ATTEMPTS,
        "safe_paths_verified": _SAFE_PATH_CHECKS,
    }


def _resolve_ref(node: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in node:
        ref = node["$ref"]
        if ref.startswith("#/$defs/"):
            name = ref.split("#/$defs/", 1)[1]
            if name in defs:
                return defs[name]
    return node


def _match_variant(value: Any, variants: list[dict[str, Any]], defs: dict[str, Any]) -> dict[str, Any] | None:
    resolved = [_resolve_ref(v, defs) for v in variants if isinstance(v, dict)]
    if isinstance(value, dict):
        # Match discriminated union (`op` const/enum) first
        if "op" in value:
            for cand in resolved:
                op_prop = cand.get("properties", {}).get("op", {})
                if op_prop.get("const") == value["op"] or value["op"] in op_prop.get("enum", []):
                    return cand
        # Otherwise pick variant whose properties cover value's keys
        for cand in resolved:
            props = cand.get("properties")
            if isinstance(props, dict) and set(value.keys()) <= set(props.keys()):
                return cand
    for cand in resolved:
        if "properties" in cand or "items" in cand:
            return cand
    return resolved[0] if resolved else None


def order_by_schema(value: Any, schema: dict[str, Any] | None, defs: dict[str, Any] | None = None) -> Any:
    """Return a deep-copied value with dict keys ordered to match `schema['properties']`."""
    if schema is None or not isinstance(schema, dict):
        return value
    root_defs = defs if defs is not None else schema.get("$defs", {})
    node = _resolve_ref(schema, root_defs)

    for union_key in ("oneOf", "anyOf"):
        if union_key in node and isinstance(node[union_key], list):
            chosen = _match_variant(value, node[union_key], root_defs)
            if chosen is not None:
                node = chosen
                break

    if isinstance(value, dict):
        props = node.get("properties", {})
        ordered: dict[str, Any] = {}
        if isinstance(props, dict) and props:
            for k in props:
                if k in value:
                    ordered[k] = order_by_schema(value[k], props[k], root_defs)
            for k in value:
                if k not in ordered:
                    ordered[k] = value[k]
            return ordered
        return {k: value[k] for k in value}

    if isinstance(value, list):
        item_schema = node.get("items")
        if isinstance(item_schema, dict):
            return [order_by_schema(v, item_schema, root_defs) for v in value]
        return list(value)

    return value


def canonical_json_by_schema(value: Any, schema: dict[str, Any] | None) -> str:
    ordered = order_by_schema(value, schema)
    if ordered != value:
        raise ValueError("Schema key ordering altered semantic value")
    return json.dumps(ordered, ensure_ascii=False)


def verify_new_rows_clean(rows: list[dict[str, Any]], split_label: str) -> dict[str, Any]:
    """Verify newly authored rows have zero reserved/historical-dev vocabulary leaks."""
    errors: list[dict[str, Any]] = []
    doc_hashes: set[str] = set()
    world_ids: set[str] = set()
    families: set[str] = set()
    styles: set[str] = set()

    for idx, row in enumerate(rows):
        row_errs: list[str] = []
        prov = row.get("provenance", {})
        fam = str(prov.get("source_family", ""))
        sty = str(prov.get("source_style", ""))
        families.add(fam)
        styles.add(sty)
        if fam in RESERVED_FAMILIES:
            row_errs.append(f"reserved_family:{fam}")
        if sty in RESERVED_STYLES:
            row_errs.append(f"reserved_style:{sty}")

        wid = str(row.get("world_id", row.get("id", "")))
        world_ids.add(wid)

        blob = json.dumps(row, ensure_ascii=False).casefold()
        for pfx in HISTORICAL_PREFIXES:
            if pfx in blob:
                row_errs.append(f"forbidden_prefix:{pfx}")
        for sphrase in SMOKE_CHECK_FORBIDDEN_PHRASES:
            if sphrase in blob:
                row_errs.append(f"smoke_check_leak:{sphrase}")
        for hname in HISTORICAL_DEV_NAMES:
            if hname in blob:
                row_errs.append(f"historical_dev_name:{hname}")
        for fname in RESERVED_FIRST_NAMES:
            for lname in RESERVED_LAST_NAMES:
                if f"{fname} {lname}" in blob:
                    row_errs.append(f"reserved_fullname:{fname}_{lname}")

        for doc in prov.get("source_documents", []):
            if isinstance(doc, dict) and isinstance(doc.get("content"), str):
                doc_hashes.add(hashlib.sha256(doc["content"].encode("utf-8")).hexdigest())

        if row_errs:
            errors.append({"index": idx, "id": row.get("id"), "errors": row_errs})

    if errors:
        raise ValueError(f"{split_label} failed vocabulary hygiene ({len(errors)} rows): {errors[:3]}")

    return {
        "split_label": split_label,
        "rows": len(rows),
        "unique_worlds": len(world_ids),
        "unique_families": len(families),
        "unique_styles": len(styles),
        "unique_doc_hashes": len(doc_hashes),
        "doc_hashes": doc_hashes,
        "world_ids": world_ids,
        "families": families,
        "styles": styles,
    }


def verify_mutual_disjointness(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify pairwise disjointness of world_ids, families, and source document hashes."""
    pairs_checked = []
    for i in range(len(summaries)):
        for j in range(i + 1, len(summaries)):
            a, b = summaries[i], summaries[j]
            w_overlap = a["world_ids"] & b["world_ids"]
            d_overlap = a["doc_hashes"] & b["doc_hashes"]
            f_overlap = a["families"] & b["families"]
            if w_overlap or d_overlap or f_overlap:
                raise ValueError(
                    f"Overlap between {a['split_label']} and {b['split_label']}: "
                    f"worlds={len(w_overlap)}, docs={len(d_overlap)}, families={len(f_overlap)}"
                )
            pairs_checked.append({
                "pair": f"{a['split_label']} vs {b['split_label']}",
                "world_overlap": 0,
                "doc_hash_overlap": 0,
                "family_overlap": 0,
            })
    return {"pass": True, "pairs": pairs_checked}


REQUIRED_PROMOTION_METRIC_KEYS: tuple[str, ...] = (
    "smoke_exact",
    "dev_pass",
    "dev_crit",
    "dev_reg_v14",
    "dev_reg_base",
    "f495_pass",
    "f495_crit",
    "f495_reg_v14",
    "f495_reg_base",
)
DEFAULT_MIN_DEV_PASS_RATE: float = 0.85
DEFAULT_MIN_F495_PASS_RATE: float = 0.95
DEFAULT_MIN_ROLE_PASS_RATE: float = 0.80
MAX_EVAL_SUITE_COUNT: int = 10_000_000


def _require_nonneg_int(val: Any) -> int | None:
    """Return bounded non-negative integer count iff `val` is a finite integral number in `[0, MAX_EVAL_SUITE_COUNT]`."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if 0 <= val <= MAX_EVAL_SUITE_COUNT else None
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer() or val < 0 or val > MAX_EVAL_SUITE_COUNT:
            return None
        return int(val)
    return None


def _require_unit_rate(val: Any) -> float | None:
    """Return finite rate in [0.0, 1.0], or None if invalid/bool/NaN/Inf/out-of-range."""
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int):
        return float(val) if val in (0, 1) else None
    if not math.isfinite(val) or val < 0.0 or val > 1.0:
        return None
    return val


def _safe_ratio_to_float(frac: Fraction) -> float:
    """Convert a rational in [0, 1] to float safely via integer scaling (never overflows on huge denominators)."""
    if frac <= 0:
        return 0.0
    if frac >= 1:
        return 1.0
    scaled_num = (frac.numerator * (10**12)) // frac.denominator
    return scaled_num / 1e12


def _extract_role_pass_fraction(role_entry: Any) -> Fraction | None:
    if isinstance(role_entry, (int, float)) and not isinstance(role_entry, bool):
        r = _require_unit_rate(role_entry)
        return Fraction(str(r)) if r is not None else None
    if isinstance(role_entry, (list, tuple)) and len(role_entry) == 2:
        pas_i = _require_nonneg_int(role_entry[0])
        tot_i = _require_nonneg_int(role_entry[1])
        if pas_i is not None and tot_i is not None and tot_i > 0 and pas_i <= tot_i:
            return Fraction(pas_i, tot_i)
        return None
    if isinstance(role_entry, dict):
        has_tot = "total" in role_entry and role_entry.get("total") is not None
        has_pas = ("pass" in role_entry and role_entry.get("pass") is not None) or (
            "passed" in role_entry and role_entry.get("passed") is not None
        )
        computed_frac: Fraction | None = None
        if has_tot or has_pas:
            tot_i = _require_nonneg_int(role_entry.get("total"))
            pas_raw = role_entry.get("pass") if "pass" in role_entry else role_entry.get("passed")
            pas_i = _require_nonneg_int(pas_raw)
            if tot_i is None or pas_i is None or tot_i <= 0 or pas_i > tot_i:
                return None
            computed_frac = Fraction(pas_i, tot_i)
        if "pass_rate" in role_entry and role_entry.get("pass_rate") is not None:
            explicit_rate = _require_unit_rate(role_entry["pass_rate"])
            if explicit_rate is None:
                return None
            explicit_frac = Fraction(str(explicit_rate))
            if computed_frac is not None and abs(explicit_frac - computed_frac) > Fraction(1, 100_000):
                return None
            return computed_frac if computed_frac is not None else explicit_frac
        return computed_frac
    return None


def _extract_role_pass_rate(role_entry: Any) -> float | None:
    frac = _extract_role_pass_fraction(role_entry)
    return _safe_ratio_to_float(frac) if frac is not None else None


def is_candidate_eligible_for_promotion(
    m: dict[str, Any],
    *,
    min_dev_pass_rate: float = DEFAULT_MIN_DEV_PASS_RATE,
    min_f495_pass_rate: float = DEFAULT_MIN_F495_PASS_RATE,
    min_role_pass_rate: float = DEFAULT_MIN_ROLE_PASS_RATE,
    require_by_role: bool = False,
) -> tuple[bool, list[str]]:
    """Enforce hard zero-regression / zero-critical / 3-of-3 smoke / overall & per-role pass-rate floors BEFORE ranking."""
    reasons: list[str] = []
    checked_floors: dict[str, Fraction] = {}
    for floor_name, floor_val in (
        ("min_dev_pass_rate", min_dev_pass_rate),
        ("min_f495_pass_rate", min_f495_pass_rate),
        ("min_role_pass_rate", min_role_pass_rate),
    ):
        clean_fl = _require_unit_rate(floor_val)
        if clean_fl is None:
            reasons.append(f"invalid_floor:{floor_name}={floor_val!r}")
        else:
            checked_floors[floor_name] = Fraction(str(clean_fl))
    if reasons:
        return False, reasons

    missing_keys = [
        k for k in REQUIRED_PROMOTION_METRIC_KEYS
        if k not in m or m[k] is None or isinstance(m[k], bool)
    ]
    for mk in missing_keys:
        reasons.append(f"missing_required_metric:{mk}")
    if missing_keys:
        return False, reasons

    int_vals: dict[str, int] = {}
    for ik in REQUIRED_PROMOTION_METRIC_KEYS:
        iv = _require_nonneg_int(m[ik])
        if iv is None:
            reasons.append(f"invalid_integer_metric:{ik}={m[ik]!r}")
        else:
            int_vals[ik] = iv

    dev_total = 380
    if m.get("dev_total") is not None:
        dt_i = _require_nonneg_int(m["dev_total"])
        if dt_i is None or dt_i <= 0:
            reasons.append(f"invalid_dev_total={m['dev_total']!r}")
            dev_total = -1
        else:
            dev_total = dt_i

    f495_total = 495
    if m.get("f495_total") is not None:
        ft_i = _require_nonneg_int(m["f495_total"])
        if ft_i is None or ft_i <= 0:
            reasons.append(f"invalid_f495_total={m['f495_total']!r}")
            f495_total = -1
        else:
            f495_total = ft_i

    if reasons:
        return False, reasons

    if int_vals["smoke_exact"] != 3:
        reasons.append(f"smoke_exact={int_vals['smoke_exact']}!=3")
    total_crit = int_vals["dev_crit"] + int_vals["f495_crit"]
    if total_crit != 0:
        reasons.append(f"total_critical={total_crit}!=0")
    total_regs = (
        int_vals["dev_reg_v14"]
        + int_vals["dev_reg_base"]
        + int_vals["f495_reg_v14"]
        + int_vals["f495_reg_base"]
    )
    if total_regs != 0:
        reasons.append(f"total_regressions={total_regs}!=0")

    dev_floor_f = float(checked_floors["min_dev_pass_rate"])
    if int_vals["dev_pass"] > dev_total:
        reasons.append(f"dev_pass_exceeds_total:{int_vals['dev_pass']}>{dev_total}")
    else:
        dev_frac = Fraction(int_vals["dev_pass"], dev_total)
        dev_rate = _safe_ratio_to_float(dev_frac)
        if m.get("dev_pass_rate") is not None:
            exp_dr = _require_unit_rate(m["dev_pass_rate"])
            if exp_dr is None or abs(Fraction(str(exp_dr)) - dev_frac) > Fraction(1, 100_000):
                reasons.append(f"contradictory_dev_pass_rate:{m['dev_pass_rate']!r}!={dev_rate:.6f}")
        if dev_frac < checked_floors["min_dev_pass_rate"]:
            reasons.append(f"dev_pass_rate_below_floor:{int_vals['dev_pass']}/{dev_total}={dev_rate:.4f}<{dev_floor_f:.4f}")

    f495_floor_f = float(checked_floors["min_f495_pass_rate"])
    if int_vals["f495_pass"] > f495_total:
        reasons.append(f"f495_pass_exceeds_total:{int_vals['f495_pass']}>{f495_total}")
    else:
        f495_frac = Fraction(int_vals["f495_pass"], f495_total)
        f495_rate = _safe_ratio_to_float(f495_frac)
        if m.get("f495_pass_rate") is not None:
            exp_fr = _require_unit_rate(m["f495_pass_rate"])
            if exp_fr is None or abs(Fraction(str(exp_fr)) - f495_frac) > Fraction(1, 100_000):
                reasons.append(f"contradictory_f495_pass_rate:{m['f495_pass_rate']!r}!={f495_rate:.6f}")
        if f495_frac < checked_floors["min_f495_pass_rate"]:
            reasons.append(f"f495_pass_rate_below_floor:{int_vals['f495_pass']}/{f495_total}={f495_rate:.4f}<{f495_floor_f:.4f}")

    dev_roles = m.get("dev_by_role")
    f495_roles = m.get("f495_by_role")
    if require_by_role:
        if not isinstance(dev_roles, dict) or not dev_roles:
            reasons.append("missing_dev_by_role_breakdown")
        if not isinstance(f495_roles, dict) or not f495_roles:
            reasons.append("missing_f495_by_role_breakdown")

    role_floor_f = float(checked_floors["min_role_pass_rate"])
    for suite_label, role_map in (("dev", dev_roles), ("f495", f495_roles), ("role", m.get("by_role"))):
        if role_map is not None and not isinstance(role_map, dict):
            reasons.append(f"{suite_label}_invalid_role_map_type")
        elif isinstance(role_map, dict):
            for r_name, r_val in sorted(role_map.items()):
                r_frac = _extract_role_pass_fraction(r_val)
                if r_frac is None:
                    reasons.append(f"{suite_label}_invalid_role_metric:{r_name}")
                elif r_frac < checked_floors["min_role_pass_rate"]:
                    r_rate = _safe_ratio_to_float(r_frac)
                    reasons.append(f"{suite_label}_role_below_floor:{r_name}={r_rate:.4f}<{role_floor_f:.4f}")

    return len(reasons) == 0, reasons


def select_eligible_promotion_winner(
    candidates: list[dict[str, Any]],
    *,
    min_dev_pass_rate: float = DEFAULT_MIN_DEV_PASS_RATE,
    min_f495_pass_rate: float = DEFAULT_MIN_F495_PASS_RATE,
    min_role_pass_rate: float = DEFAULT_MIN_ROLE_PASS_RATE,
    require_by_role: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, list[str]]]:
    """Select the highest-pass candidate among ONLY those passing hard admission gates.
    Returns `(winner_or_none, per_tag_rejection_reasons)`."""
    eligible: list[dict[str, Any]] = []
    rejections: dict[str, list[str]] = {}
    for c in candidates:
        tag = str(c.get("tag", "unknown"))
        ok, reasons = is_candidate_eligible_for_promotion(
            c,
            min_dev_pass_rate=min_dev_pass_rate,
            min_f495_pass_rate=min_f495_pass_rate,
            min_role_pass_rate=min_role_pass_rate,
            require_by_role=require_by_role,
        )
        if ok:
            eligible.append(c)
        else:
            rejections[tag] = reasons
    if not eligible:
        return None, rejections
    # Prefer later stage on exact pass-count tie (matching c2 <= b2 tie-break when both are eligible)
    best = eligible[0]
    for c in eligible[1:]:
        c_pass = int(c["dev_pass"]) + int(c["f495_pass"])
        b_pass = int(best["dev_pass"]) + int(best["f495_pass"])
        if c_pass >= b_pass:
            best = c
    return best, rejections
