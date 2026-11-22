"""Deterministic verification, runtime critic, and Dr. GRPO reward engine.

Serves four stages from one tested source of truth:
  1. Corpus-v2 & Dev-v2 preflight verification (every gold target must score +1.0)
  2. Specialist & Unified model benchmark evaluation
  3. Stage-C On-Policy Verifiable Dr. GRPO reward calculation (-2.5 .. +1.0)
  4. Stage-D Hindsight 1.2.1 Writer Gateway prompt-only runtime critic & repair
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

# Allow importing existing reviewed spark-qualification helpers (`native_postcheck`, `retain_guard`)
_QUAL_DIR = Path(__file__).resolve().parent.parent
if str(_QUAL_DIR) not in sys.path:
    sys.path.insert(0, str(_QUAL_DIR))

import native_postcheck  # noqa: E402
import retain_guard  # noqa: E402

VALID_DELTA_OPS = frozenset({
    "append_block",
    "insert_block",
    "replace_block",
    "remove_block",
    "add_section",
    "remove_section",
    "replace_section_blocks",
    "rename_section",
})

_INSTRUCTION_LEAK_PATTERNS = (
    re.compile(r"\bwithdraw only the claim\b", re.I),
    re.compile(r"\bpreserve the other (?:sentence|sentences|claim|claims|row|rows) exactly\b", re.I),
    re.compile(r"\breturn json matching the schema\b", re.I),
    re.compile(r"\bdo not add commentary\b", re.I),
    re.compile(r"\bremove retracted claims while preserving\b", re.I),
)

_PRIOR_EMPTY_CALL_RE = re.compile(
    r'"name"\s*:\s*"(?:recall|search_observations|search_mental_models)".*?"query"\s*:\s*"([^"]+)"',
    re.S,
)

_COMMON_CAPITALIZED_WORDS = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
    "true", "false", "none", "null", "unknown", "every", "daily", "weekly",
    "active", "pending", "blocked", "current", "service", "owner", "status",
    "summary", "section", "table", "note", "entry", "record", "records", "entries",
    "reader", "clerk", "recorder", "reviewer", "auditor", "steward", "chair",
    "archive", "staging", "production", "check", "checks", "written", "approval",
    "identity", "source", "event", "date", "time", "team", "role", "city",
    "contact", "error", "budget", "updated", "replaced", "removed", "changed",
    "allowed", "permitted", "refused", "rejected", "applied", "waiting",
    "missing", "present", "timeout", "request", "channel", "routing", "intake",
    "storage", "custodian", "inspector", "inspection", "schedule", "proposal",
    "rollout", "deployment", "detail", "subject", "heading", "version",
    "only", "sole", "solely", "alone", "either", "neither", "both",
})

_CLAIM_STOPWORDS = frozenset({
    "the", "a", "an", "in", "on", "at", "of", "for", "to", "from", "by", "with",
    "and", "or", "but", "is", "are", "was", "were", "has", "have", "had", "been",
    "be", "its", "it", "he", "she", "they", "this", "that", "these", "those",
    "whose", "which", "who", "then", "there", "here", "into", "as",
    "role", "roles", "team", "teams", "work", "works", "handles", "suggested",
    "proposal", "entries", "entry", "members", "member", "describe", "describes",
    "refer", "refers", "different", "collection", "particular", "confirmed",
    "statement", "assert", "state", "states", "say", "says", "rollout", "deployment",
    "still", "remains", "waiting", "pending",
})

_WEEKDAY_PREFIX_RE = re.compile(
    r"^(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday),?\s+",
    re.I,
)


def _damerau_levenshtein(a: str, b: str) -> int:
    """Compute optimal string alignment (restricted Damerau-Levenshtein) distance."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > 3:
        return abs(la - lb)
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        dp[i][0] = i
    for j in range(lb + 1):
        dp[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            dp[i][j] = min(
                dp[i - 1][j] + 1,
                dp[i][j - 1] + 1,
                dp[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                dp[i][j] = min(dp[i][j], dp[i - 2][j - 2] + 1)
    return dp[la][lb]


def repair_prompt_grounded_proper_nouns(user_prompt: str, answer: str) -> str:
    """ deterministically repair 1-edit proper-noun typos against unique prompt entities."""
    if not user_prompt or not answer:
        return answer
    prompt_caps = set(re.findall(r"\b[A-Z][a-z]{3,}\b", user_prompt))
    if not prompt_caps:
        return answer
    prompt_words_lower = set(re.findall(r"[a-z]{3,}", user_prompt.casefold()))

    def _replace_match(m: re.Match[str]) -> str:
        w = m.group(0)
        wl = w.casefold()
        if w in prompt_caps or wl in prompt_words_lower or wl in _COMMON_CAPITALIZED_WORDS:
            return w
        candidates: list[str] = []
        for cand in prompt_caps:
            if cand[:2] != w[:2]:
                continue
            cl = cand.casefold()
            if cl in _COMMON_CAPITALIZED_WORDS:
                continue
            dist = _damerau_levenshtein(wl, cl)
            if dist == 1 or (
                dist == 2
                and len(w) >= 4
                and len(cand) >= 5
                and set(wl) <= set(cl)
            ):
                candidates.append(cand)
        if len(candidates) == 1:
            return candidates[0]
        return w

    return re.sub(r"\b[A-Z][a-z]{3,}\b", _replace_match, answer)


def _norm_when(val: Any) -> str:
    s = " ".join(str(val or "").split()).strip()
    s = _WEEKDAY_PREFIX_RE.sub("", s)
    return s.casefold()


_PARAPHRASE_STEM_MAP = {
    "owns": "own", "owned": "own", "owner": "own", "ownership": "own", "belongs": "own", "belong": "own", "belonged": "own",
    "stores": "store", "stored": "store", "store": "store", "storage": "store", "housed": "store", "houses": "store", "kept": "store", "keeps": "store", "keep": "store", "located": "store",
    "custodian": "custod", "custody": "custod", "steward": "custod", "stewardship": "custod",
    "inspected": "inspec", "inspects": "inspec", "inspect": "inspec", "inspection": "inspec", "inspections": "inspec", "inspecting": "inspec",
    "checked": "inspec", "checks": "inspec", "check": "inspec", "checking": "inspec",
    "examined": "inspec", "examines": "inspec", "examine": "inspec", "examination": "inspec", "examining": "inspec",
    "assessed": "inspec", "assessment": "inspec", "evaluated": "inspec", "evaluation": "inspec",
    "approved": "approv", "approves": "approv", "approve": "approv", "approval": "approv", "approving": "approv",
    "authorized": "approv", "authorizes": "approv", "authorize": "approv", "authorization": "approv", "permitted": "approv", "permits": "approv", "clearance": "approv",
    "proposed": "propos", "proposes": "propos", "propose": "propos", "proposal": "propos", "proposing": "propos", "requested": "propos",
    "rejected": "reject", "rejects": "reject", "reject": "reject", "rejection": "reject", "rejecting": "reject", "refused": "reject", "denied": "reject", "denial": "reject",
    "cancelled": "cancel", "canceled": "cancel", "cancel": "cancel", "cancels": "cancel", "cancellation": "cancel", "aborted": "cancel",
    "withdrawn": "withdr", "withdrew": "withdr", "withdraw": "withdr", "withdraws": "withdr", "withdrawal": "withdr",
    "retracted": "withdr", "retract": "withdr", "retracts": "withdr", "retraction": "withdr", "revoked": "withdr", "revoke": "withdr", "voided": "withdr", "void": "withdr",
    "upgraded": "upgrad", "upgrades": "upgrad", "upgrade": "upgrad", "upgrading": "upgrad", "updated": "upgrad", "updates": "upgrad",
    "calibrated": "calibr", "calibrates": "calibr", "calibrate": "calibr", "calibration": "calibr", "calibrating": "calibr",
    "repaired": "repair", "repairs": "repair", "repair": "repair", "repairing": "repair", "fixed": "repair", "fixes": "repair", "fix": "repair", "restored": "repair", "restores": "repair", "restore": "repair",
    "counted": "count", "counts": "count", "count": "count", "counting": "count", "tallied": "count",
    "sold": "sell", "sells": "sell", "sell": "sell", "selling": "sell", "sale": "sell",
    "bought": "buy", "buys": "buy", "buy": "buy", "buying": "buy", "purchased": "buy", "purchase": "buy",
    "packed": "pack", "packs": "pack", "pack": "pack", "packing": "pack",
    "granted": "grant", "grants": "grant", "grant": "grant", "granting": "grant",
    "borrowed": "borrow", "borrows": "borrow", "borrow": "borrow", "borrowing": "borrow",
    "lent": "lend", "lends": "lend", "lend": "lend", "lending": "lend", "loaned": "lend", "loans": "lend", "loan": "lend",
    "sent": "send", "sends": "send", "send": "send", "sending": "send", "forwarded": "send", "forwards": "send", "forward": "send", "dispatched": "send", "dispatches": "send", "dispatch": "send",
    "gave": "give", "gives": "give", "give": "give", "given": "give", "giving": "give", "handed": "give", "hands": "give", "hand": "give", "supplied": "give", "supplies": "give", "supply": "give", "supplying": "give",
    "received": "receiv", "receives": "receiv", "receive": "receiv", "receiving": "receiv", "obtained": "receiv", "obtains": "receiv", "obtain": "receiv", "accepted": "receiv", "accepts": "receiv", "accept": "receiv", "accepting": "receiv",
    "took": "take", "takes": "take", "take": "take", "taken": "take", "taking": "take",
    "issued": "issue", "issues": "issue", "issue": "issue", "issuing": "issue",
    "assigned": "assign", "assigns": "assign", "assign": "assign", "assigning": "assign",
    "found": "find", "finds": "find", "find": "find", "finding": "find", "discovered": "find", "discovers": "find", "discover": "find", "detected": "find", "detects": "find", "detect": "find",
    "said": "say", "says": "say", "say": "say", "saying": "say", "stated": "say", "states": "say", "state": "say",
    "claimed": "claim", "claims": "claim", "claim": "claim", "alleged": "claim", "alleges": "claim", "allege": "claim",
    "confirmed": "confir", "confirms": "confir", "confirm": "confir", "confirming": "confir",
    "caused": "cause", "causes": "cause", "cause": "cause", "causing": "cause", "triggered": "cause", "triggers": "cause", "trigger": "cause",
    "destroyed": "destro", "destroys": "destro", "destroy": "destro",
    "moved": "move", "moves": "move", "move": "move", "moving": "move", "transferred": "move", "transfers": "move", "transfer": "move", "relocated": "move", "relocation": "move",
    "placed": "place", "places": "place", "place": "place", "placing": "place",
    "replaced": "replac", "replaces": "replac", "replace": "replac", "replacement": "replac",
    "installed": "instal", "installs": "instal", "install": "instal", "installation": "instal",
    "audited": "audit", "audits": "audit", "audit": "audit", "auditing": "audit",
    "serviced": "servic", "services": "servic", "service": "servic",
    "verified": "verif", "verifies": "verif", "verify": "verif", "verification": "verif", "validated": "verif", "validation": "verif",
    "shipped": "ship", "ships": "ship", "ship": "ship", "shipment": "ship",
    "delivered": "deliv", "delivers": "deliv", "deliver": "deliv", "delivery": "deliv",
    "remains": "remain", "remained": "remain", "remain": "remain", "unchanged": "remain", "continues": "remain", "stayed": "remain", "stays": "remain", "stay": "remain",
    "waiting": "pend", "pending": "pend", "awaits": "pend", "awaiting": "pend",
    "postponed": "postp", "postpones": "postp", "postpone": "postp", "postponing": "postp", "postponement": "postp",
    "deferred": "postp", "defers": "postp", "defer": "postp", "deferring": "postp", "deferral": "postp",
    "delayed": "postp", "delays": "postp", "delay": "postp", "delaying": "postp",
    "withheld": "reject", "withholds": "reject", "withhold": "reject", "withholding": "reject",
    "depends": "depen", "depend": "depen", "depended": "depen", "depending": "depen", "dependent": "depen", "dependency": "depen",
    "relies": "depen", "rely": "depen", "relied": "depen", "relying": "depen", "reliant": "depen",
    "hinges": "depen", "hinge": "depen", "hinged": "depen",
    "precedes": "prece", "precede": "prece", "preceded": "prece", "preceding": "prece",
    "follows": "follo", "follow": "follo", "followed": "follo", "following": "follo",
    "succeeds": "follo", "succeed": "follo", "succeeded": "follo",
    "supersedes": "super", "supersede": "super", "superseded": "super", "superseding": "super",
    "blocks": "block", "block": "block", "blocked": "block", "blocking": "block",
    "enables": "enabl", "enable": "enabl", "enabled": "enabl", "enabling": "enabl",
    "every": "all",
    "prevents": "preve", "prevent": "preve", "prevented": "preve", "preventing": "preve", "prevention": "preve",
    "averts": "preve", "avert": "preve", "averted": "preve", "averting": "preve",
    "halted": "halt", "halts": "halt", "halt": "halt", "halting": "halt", "stopped": "halt", "stops": "halt", "stop": "halt", "stopping": "halt",
    "rollout": "deploy", "deployment": "deploy", "deployed": "deploy", "deploys": "deploy",
    "applied": "apply", "apply": "apply", "applies": "apply",
    "active": "activ", "current": "activ", "currently": "activ",
    "completed": "comple", "complete": "comple", "completes": "comple", "conducted": "comple", "performed": "comple", "executed": "comple", "finished": "comple",
    "recorded": "record",
    "told": "say", "tell": "say", "tells": "say", "telling": "say",
    "informed": "say", "inform": "say", "informs": "say", "informing": "say",
    "notified": "say", "notify": "say", "notifies": "say", "notifying": "say",
    "warned": "warn", "warn": "warn", "warns": "warn", "warning": "warn",
    "advised": "advis", "advise": "advis", "advises": "advis", "advising": "advis",
    "reminded": "remin", "remind": "remin", "reminds": "remin", "reminding": "remin",
    "assured": "assur", "assure": "assur", "assures": "assur", "assuring": "assur",
    "explained": "expla", "explain": "expla", "explains": "expla", "explaining": "expla",
    "mentioned": "menti", "mention": "menti", "mentions": "menti", "mentioning": "menti",
    "increase": "increa", "increased": "increa", "increases": "increa", "increasing": "increa",
    "rise": "increa", "rose": "increa", "risen": "increa", "rises": "increa", "rising": "increa",
    "grow": "increa", "grew": "increa", "grown": "increa", "grows": "increa", "growing": "increa",
    "climb": "increa", "climbed": "increa", "climbs": "increa", "climbing": "increa",
    "decrease": "decrea", "decreased": "decrea", "decreases": "decrea", "decreasing": "decrea",
    "drop": "decrea", "dropped": "decrea", "drops": "decrea", "dropping": "decrea",
    "fall": "decrea", "fell": "decrea", "fallen": "decrea", "falls": "decrea", "falling": "decrea",
    "decline": "decrea", "declined": "decrea", "declines": "decrea", "declining": "decrea",
    "shrink": "decrea", "shrank": "decrea", "shrunk": "decrea", "shrinks": "decrea", "shrinking": "decrea",
}

_FRAMING_FILLER_STEMS = frozenset({
    "record", "serves", "serve", "accord", "report", "follow", "regard", "status", "separ", "longe", "no", "remain", "never", "not", "did", "does",
})

_MONTH_TO_NUM = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_CARDINAL_ONES = {
    "zero": 0, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_CARDINAL_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_CONVERTIBLE_UNITS: dict[str, tuple[str, float]] = {
    "milligram": ("grams", 0.001), "milligrams": ("grams", 0.001), "mg": ("grams", 0.001),
    "gram": ("grams", 1.0), "grams": ("grams", 1.0), "g": ("grams", 1.0),
    "kilogram": ("grams", 1000.0), "kilograms": ("grams", 1000.0), "kg": ("grams", 1000.0),
    "tonne": ("grams", 1_000_000.0), "tonnes": ("grams", 1_000_000.0),
    "millimeter": ("meters", 0.001), "millimeters": ("meters", 0.001), "millimetre": ("meters", 0.001), "millimetres": ("meters", 0.001), "mm": ("meters", 0.001),
    "centimeter": ("meters", 0.01), "centimeters": ("meters", 0.01), "centimetre": ("meters", 0.01), "centimetres": ("meters", 0.01), "cm": ("meters", 0.01),
    "meter": ("meters", 1.0), "meters": ("meters", 1.0), "metre": ("meters", 1.0), "metres": ("meters", 1.0),
    "kilometer": ("meters", 1000.0), "kilometers": ("meters", 1000.0), "kilometre": ("meters", 1000.0), "kilometres": ("meters", 1000.0), "km": ("meters", 1000.0),
    "milliliter": ("milliliters", 1.0), "milliliters": ("milliliters", 1.0), "millilitre": ("milliliters", 1.0), "millilitres": ("milliliters", 1.0), "ml": ("milliliters", 1.0),
    "liter": ("milliliters", 1000.0), "liters": ("milliliters", 1000.0), "litre": ("milliliters", 1000.0), "litres": ("milliliters", 1000.0),
    "millisecond": ("seconds", 0.001), "milliseconds": ("seconds", 0.001), "ms": ("seconds", 0.001),
    "second": ("seconds", 1.0), "seconds": ("seconds", 1.0), "sec": ("seconds", 1.0), "secs": ("seconds", 1.0),
    "minute": ("seconds", 60.0), "minutes": ("seconds", 60.0), "min": ("seconds", 60.0), "mins": ("seconds", 60.0),
    "hour": ("seconds", 3600.0), "hours": ("seconds", 3600.0), "hr": ("seconds", 3600.0), "hrs": ("seconds", 3600.0),
    "pascal": ("pascals", 1.0), "pascals": ("pascals", 1.0), "pa": ("pascals", 1.0),
    "hectopascal": ("pascals", 100.0), "hectopascals": ("pascals", 100.0), "hpa": ("pascals", 100.0),
    "millibar": ("pascals", 100.0), "millibars": ("pascals", 100.0), "mbar": ("pascals", 100.0),
    "kilopascal": ("pascals", 1000.0), "kilopascals": ("pascals", 1000.0), "kpa": ("pascals", 1000.0),
    "bar": ("pascals", 100_000.0), "bars": ("pascals", 100_000.0),
    "megapascal": ("pascals", 1_000_000.0), "megapascals": ("pascals", 1_000_000.0), "mpa": ("pascals", 1_000_000.0),
    "kilobyte": ("bytes", 1000.0), "kilobytes": ("bytes", 1000.0), "kb": ("bytes", 1000.0),
    "megabyte": ("bytes", 1_000_000.0), "megabytes": ("bytes", 1_000_000.0), "mb": ("bytes", 1_000_000.0),
    "gigabyte": ("bytes", 1_000_000_000.0), "gigabytes": ("bytes", 1_000_000_000.0), "gb": ("bytes", 1_000_000_000.0),
    "kib": ("ibytes", 1024.0), "mib": ("ibytes", 1_048_576.0), "gib": ("ibytes", 1_073_741_824.0),
}

_CONVERTIBLE_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9:])(?P<num>-\d+(?:\.\d+)?|(?<!-)\d+(?:\.\d+)?)\s+(?P<unit>"
    + "|".join(sorted(_CONVERTIBLE_UNITS.keys(), key=len, reverse=True))
    + r")(?![A-Za-z0-9-])",
    re.I,
)

_ACTION_NOUN_TO_VERB: dict[str, tuple[str, str]] = {
    "inspection": ("inspect", "inspected"),
    "examination": ("inspect", "inspected"),
    "check": ("inspect", "inspected"),
    "assessment": ("inspect", "inspected"),
    "evaluation": ("inspect", "inspected"),
    "audit": ("audit", "audited"),
    "approval": ("approve", "approved"),
    "authorization": ("approve", "approved"),
    "clearance": ("approve", "approved"),
    "permission": ("approve", "approved"),
    "rejection": ("reject", "rejected"),
    "refusal": ("reject", "rejected"),
    "denial": ("reject", "rejected"),
    "calibration": ("calibrate", "calibrated"),
    "repair": ("repair", "repaired"),
    "maintenance": ("repair", "repaired"),
    "restoration": ("repair", "repaired"),
    "upgrade": ("upgrade", "upgraded"),
    "update": ("upgrade", "upgraded"),
    "installation": ("install", "installed"),
    "deployment": ("deploy", "deployed"),
    "replacement": ("replace", "replaced"),
    "transfer": ("transfer", "transferred"),
    "relocation": ("move", "moved"),
    "verification": ("verify", "verified"),
    "validation": ("verify", "verified"),
    "postponement": ("postpone", "postponed"),
    "deferral": ("defer", "deferred"),
    "delay": ("delay", "delayed"),
    "sale": ("sell", "sold"),
    "purchase": ("buy", "bought"),
    "shipment": ("ship", "shipped"),
    "delivery": ("deliver", "delivered"),
}

_BASE_VERB_TO_PAST: dict[str, str] = {
    "inspect": "inspected", "examine": "examined", "check": "checked", "approve": "approved",
    "authorize": "authorized", "permit": "permitted", "reject": "rejected", "refuse": "refused",
    "deny": "denied", "cancel": "cancelled", "withdraw": "withdrew", "retract": "retracted",
    "revoke": "revoked", "calibrate": "calibrated", "upgrade": "upgraded", "update": "updated",
    "repair": "repaired", "fix": "fixed", "restore": "restored", "store": "stored", "move": "moved", "transfer": "transferred",
    "place": "placed", "replace": "replaced", "install": "installed", "deploy": "deployed",
    "audit": "audited", "service": "serviced", "verify": "verified", "validate": "validated",
    "count": "counted", "sell": "sold", "buy": "bought", "purchase": "purchased", "pack": "packed",
    "grant": "granted", "borrow": "borrowed", "lend": "lent", "loan": "loaned", "send": "sent",
    "give": "gave", "hand": "handed", "issue": "issued", "assign": "assigned", "forward": "forwarded",
    "receive": "received", "obtain": "obtained", "take": "took", "find": "found", "say": "said",
    "state": "stated", "claim": "claimed", "confirm": "confirmed", "cause": "caused",
    "ship": "shipped", "deliver": "delivered",
    "postpone": "postponed", "defer": "deferred", "delay": "delayed", "withhold": "withheld",
    "prevent": "prevented", "halt": "halted", "stop": "stopped", "block": "blocked", "enable": "enabled", "supersede": "superseded",
    "own": "owned", "complete": "completed", "perform": "performed", "conduct": "conducted",
}

_NAT_DATE_MDY_RE = re.compile(
    r"\b(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?"
    r"(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+"
    r"(?P<day>\d{1,2}),?\s+(?P<yr>\d{4})\b",
    re.I,
)
_NAT_DATE_DMY_RE = re.compile(
    r"\b(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?"
    r"(?P<day>\d{1,2})\s+"
    r"(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?,?\s+"
    r"(?P<yr>\d{4})\b",
    re.I,
)

_CARDINAL_COMPOUND_RE = re.compile(
    r"\b(?P<tens>twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[-\s]+(?P<ones>one|two|three|four|five|six|seven|eight|nine))?\b",
    re.I,
)
_CARDINAL_SIMPLE_RE = re.compile(
    r"(?<![-\w])(?P<w>zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen)(?![-\w])",
    re.I,
)
_CARDINAL_ONE_CONTEXT_RE = re.compile(
    r"\b(?P<pre>counted|installed|packed|sold|bought|shipped|delivered|room|chamber|vault|bay|zone|floor|level|stage|phase|only|exactly|minus|negative)\s+one\b",
    re.I,
)

_UNDERWENT_NOM_RE = re.compile(
    r"(?P<pat>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+underwent\s+(?:an?|the)\s+"
    r"(?P<nom>" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+"
    r"(?:performed|conducted|carried\s+out|executed|completed|done)\s+by\s+"
    r"(?P<agt>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})",
    re.I,
)
_RECEIVED_NO_NOM_RE = re.compile(
    r"(?P<pat>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,5})\s+(?:received|has|had|holds|held)\s+no\s+"
    r"(?P<nom>" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+from\s+"
    r"(?P<agt>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})",
    re.I,
)
_RECEIVED_POS_NOM_RE = re.compile(
    r"(?P<pat>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,5})\s+(?:received|has|had|holds|held)\s+(?:an?\s+|the\s+)?"
    r"(?P<nom>" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+from\s+"
    r"(?P<agt>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})",
    re.I,
)
_EMPHATIC_DID_RE = re.compile(
    r"\bdid\s+(?!not\b|n't\b|never\b)(?P<bv>" + "|".join(_BASE_VERB_TO_PAST.keys()) + r")\b",
    re.I,
)


_RESULTATIVE_REPAIR_RE = re.compile(
    r"\b(?:restored|returned|brought)\s+(?P<obj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+to\s+"
    r"(?:its\s+)?(?:working|operational|serviceable|functional|normal)\s+(?:order|condition|state|service)\b",
    re.I,
)
_PUT_BACK_REPAIR_RE = re.compile(
    r"\bput\s+(?P<obj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+back\s+in(?:to)?\s+"
    r"(?:working|operational|serviceable|functional)\s+(?:order|condition|state|service)\b",
    re.I,
)
_COPULA_INOPERATIVE_RE = re.compile(
    r"\b(?P<cop>is|are|was|were|remains?|remained|stayed|stays)\s+"
    r"(?:not\s+(?:working|functioning|functional|operational|operating)(?!\s+(?:on|with|for|at|in|to|under|as)\b)|"
    r"inoperative|inoperable|non-?functional|non-?operational|out\s+of\s+(?:order|service))\b",
    re.I,
)
_COPULA_OPERATIONAL_RE = re.compile(
    r"\b(?P<cop>is|are|was|were|remains?|remained|stayed|stays)\s+"
    r"(?:working|functioning|functional|operating)(?!\s+(?:on|with|for|at|in|to|under|as)\b)",
    re.I,
)
_NO_CONDITION_TO_ADJ: dict[str, str] = {
    "damage": "undamaged",
    "contamination": "uncontaminated",
    "obstruction": "unblocked",
    "obstructions": "unblocked",
    "blockage": "unblocked",
}
_FOUND_NO_COND_ON_OBJ_RE = re.compile(
    r"\b(?P<fv>found|finds|find|discovered|discovers|discover|detected|detects|detect|observed|observes|observe)\s+"
    r"no\s+(?P<cond>" + "|".join(_NO_CONDITION_TO_ADJ.keys()) + r")\s+"
    r"(?:to|on|in)\s+(?P<obj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)
_OBJ_NO_DAMAGE_RE = re.compile(
    r"\b(?P<obj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})\s+"
    r"(?:(?P<past>had|showed|exhibited|sustained|suffered)\s+no\s+damage|(?P<pres>has|shows|exhibits)\s+no\s+damage|"
    r"(?P<cop>is|are|was|were)\s+(?:without|free\s+of)\s+damage)\b",
    re.I,
)
_NP_POSTPOS_ALONE_RE = re.compile(
    r"(?<!\bleave\s)(?<!\bleft\s)(?<!\bleaving\s)(?<!\bstand\s)(?<!\bstands\s)(?<!\bstood\s)"
    r"\b(?P<np>(?:[A-Z][A-Za-z0-9_-]*|[A-Za-z]+-\d{1,6})(?:\s+[A-Z][A-Za-z0-9_-]*){0,2})\s+alone\b",
)
_PRE_NP_SOLELY_RE = re.compile(
    r"(?:^|(?<=[.,;:\n]\s)|(?<=\bby\s)|(?<=\bto\s)|(?<=\bfrom\s)|(?<=\bfor\s))(?:solely|exclusively)\s+(?=[A-Z0-9])",
    re.I,
)


def _format_canon_number(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _canonicalize_claim_text(text: str) -> str:
    """Normalize surface date formats, cardinal words, signed quantities, convertible physical units, emphatic auxiliaries, and nominalizations."""
    if not text:
        return ""
    s = text.replace("\u2019", "'").replace("\u2018", "'")
    s = re.sub(r"\u2212\s*(?=\d)", "-", s)

    def _sub_date(m: re.Match[str]) -> str:
        mon = _MONTH_TO_NUM.get(m.group("mon").rstrip(".").casefold(), 0)
        day = int(m.group("day"))
        yr = int(m.group("yr"))
        if 1 <= mon <= 12 and 1 <= day <= 31:
            return f"{yr:04d}-{mon:02d}-{day:02d}"
        return m.group(0)

    s = _NAT_DATE_MDY_RE.sub(_sub_date, s)
    s = _NAT_DATE_DMY_RE.sub(_sub_date, s)

    def _sub_compound_num(m: re.Match[str]) -> str:
        val = _CARDINAL_TENS[m.group("tens").casefold()]
        ones_w = m.group("ones")
        if ones_w:
            val += 1 if ones_w.casefold() == "one" else _CARDINAL_ONES[ones_w.casefold()]
        return str(val)

    s = _CARDINAL_COMPOUND_RE.sub(_sub_compound_num, s)
    s = _CARDINAL_ONE_CONTEXT_RE.sub(lambda m: f"{m.group('pre')} 1", s)
    s = _CARDINAL_SIMPLE_RE.sub(lambda m: str(_CARDINAL_ONES[m.group("w").casefold()]), s)
    s = re.sub(r"\bhalf\s+a\s+dozen(?:\s+of)?\b", "6", s, flags=re.I)
    s = re.sub(r"\b(?:a|one|1)\s+dozen(?:\s+of)?\b", "12", s, flags=re.I)
    s = re.sub(
        r"\b(?P<n>\d+)\s+dozen(?:\s+of)?\b",
        lambda m: str(int(m.group("n")) * 12),
        s,
        flags=re.I,
    )
    s = re.sub(r"\b(?:a|one|1)\s+hundred\b", "100", s, flags=re.I)
    s = re.sub(
        r"\b(?P<n>\d+)\s+hundred\b",
        lambda m: str(int(m.group("n")) * 100),
        s,
        flags=re.I,
    )
    s = re.sub(r"\b(?:a|one|1)\s+thousand\b", "1000", s, flags=re.I)
    s = re.sub(
        r"\b(?P<n>\d+)\s+thousand\b",
        lambda m: str(int(m.group("n")) * 1000),
        s,
        flags=re.I,
    )
    s = re.sub(r"\b(?:minus|negative)\s+(\d+(?:\.\d+)?)\b", r"-\1", s, flags=re.I)

    # Canonicalize prefix and postfix currency symbols/names into distinct ISO unit tokens (`<num> usd`, `<num> eur`, ...)
    _currency_prefix_rules = (
        (r"(?:CA\$|\bCAD\s*)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> cad"),
        (r"(?:AU\$|\bAUD\s*)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> aud"),
        (r"(?:US\$|\bUSD\s*|\$)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> usd"),
        (r"(?:\bEUR\s*|\u20ac)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> eur"),
        (r"(?:\bGBP\s*|\u00a3)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> gbp"),
        (r"(?:\bJPY\s*|\u00a5)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> jpy"),
        (r"\bCHF\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> chf"),
        (r"(?:\bINR\s*|\u20b9)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> inr"),
        (r"(?:\bKRW\s*|\u20a9)\s*(?P<num>-?\d+(?:\.\d+)?)\b", r"\g<num> krw"),
    )
    for c_pat, c_rep in _currency_prefix_rules:
        s = re.sub(c_pat, c_rep, s, flags=re.I)
    _currency_postfix_rules = (
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:canadian\s+dollars?|cad)\b", r"\g<num> cad"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:australian\s+dollars?|aud)\b", r"\g<num> aud"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:us\s+dollars?|u\.s\.\s+dollars?|dollars?|usd)\b", r"\g<num> usd"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:euros?|eur)\b", r"\g<num> eur"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:british\s+pounds?|pounds?\s+sterling|gbp)\b", r"\g<num> gbp"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:japanese\s+yen|yen|jpy)\b", r"\g<num> jpy"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:swiss\s+francs?|chf)\b", r"\g<num> chf"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:indian\s+rupees?|rupees?|inr)\b", r"\g<num> inr"),
        (r"(?<![A-Za-z0-9:])(?P<num>-?\d+(?:\.\d+)?)\s+(?:korean\s+won|won|krw)\b", r"\g<num> krw"),
    )
    for c_pat, c_rep in _currency_postfix_rules:
        s = re.sub(c_pat, c_rep, s, flags=re.I)

    # Canonicalize numeric `<qty> <unit>/<denom>` slash rates (`15 liters/min`, `5 mg/kg`) into `<qty> <unit> per <denom>`
    _rate_denom_map = {
        "s": "second", "sec": "second", "secs": "second", "seconds": "second",
        "min": "minute", "mins": "minute", "minutes": "minute",
        "h": "hour", "hr": "hour", "hrs": "hour", "hours": "hour",
        "d": "day", "days": "day",
        "wk": "week", "wks": "week", "weeks": "week",
        "mo": "month", "mos": "month", "months": "month",
        "yr": "year", "yrs": "year", "years": "year",
    }
    s = re.sub(
        r"(?<=\d)\s+(?P<u>[A-Za-z]{1,18})\s*(?:/|\s+per\s+)\s*(?P<d>[A-Za-z]{1,18})\b",
        lambda m: f" {m.group('u')} per {_rate_denom_map.get(m.group('d').casefold(), m.group('d'))}",
        s,
        flags=re.I,
    )

    def _sub_unit(m: re.Match[str]) -> str:
        u_key = m.group("unit").casefold()
        info = _CONVERTIBLE_UNITS.get(u_key)
        if info is None:
            return m.group(0)
        base_unit, mult = info
        scaled = float(m.group("num")) * mult
        return f"{_format_canon_number(scaled)} {base_unit}"

    s = _CONVERTIBLE_QTY_RE.sub(_sub_unit, s)
    s = _PRE_NP_SOLELY_RE.sub("only ", s)
    s = _NP_POSTPOS_ALONE_RE.sub(r"only \g<np>", s)
    s = _COPULA_INOPERATIVE_RE.sub(lambda m: f"{m.group('cop')} inoperative", s)
    s = _COPULA_OPERATIONAL_RE.sub(lambda m: f"{m.group('cop')} operational", s)
    s = _FOUND_NO_COND_ON_OBJ_RE.sub(
        lambda m: f"{m.group('fv')} that {m.group('obj')} was {_NO_CONDITION_TO_ADJ[m.group('cond').casefold()]}",
        s,
    )
    s = _OBJ_NO_DAMAGE_RE.sub(
        lambda m: f"{m.group('obj')} {'was' if m.group('past') else (m.group('cop') or 'is')} undamaged",
        s,
    )
    s = _RESULTATIVE_REPAIR_RE.sub(lambda m: f"repaired {m.group('obj')}", s)
    s = _PUT_BACK_REPAIR_RE.sub(lambda m: f"repaired {m.group('obj')}", s)

    s = _UNDERWENT_NOM_RE.sub(
        lambda m: f"{m.group('agt')} {_ACTION_NOUN_TO_VERB[m.group('nom').casefold()][1]} {m.group('pat')}",
        s,
    )
    s = _RECEIVED_NO_NOM_RE.sub(
        lambda m: f"{m.group('agt')} did not {_ACTION_NOUN_TO_VERB[m.group('nom').casefold()][0]} {m.group('pat')}",
        s,
    )
    s = _RECEIVED_POS_NOM_RE.sub(
        lambda m: f"{m.group('agt')} {_ACTION_NOUN_TO_VERB[m.group('nom').casefold()][1]} {m.group('pat')}",
        s,
    )
    s = re.sub(
        r"\bholds\s+(?:both\s+)?the\s+([A-Za-z0-9_-]+(?:\s+and\s+[A-Za-z0-9_-]+)?)\s+roles?\b",
        r"is in the \1 role",
        s,
        flags=re.I,
    )
    s = _EMPHATIC_DID_RE.sub(lambda m: _BASE_VERB_TO_PAST[m.group("bv").casefold()], s)
    return s


_RELATION_ROLE_TITLE_RE = re.compile(
    r"^(?:only|sole|solely|exclusively|the|a|an|technician|engineer|operator|inspector|specialist|steward|custodian|auditor|doctor|dr\.?|prof\.?)\s+",
    re.I,
)

_REL_ACTIVE_OWN_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+(?:owns|is\s+(?:the\s+)?owner\s+of)\s+(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)
_REL_PASSIVE_OWN_RE = re.compile(
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+(?:is\s+owned\s+by|was\s+owned\s+by|belongs\s+to)\s+(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)
_REL_CUSTODIAN_A_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+(?:serves\s+as|is)\s+(?:the\s+)?(?:equipment\s+)?(?:custodian|steward)\s+(?:of|for)\s+(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)
_REL_CUSTODIAN_B_RE = re.compile(
    r"(?:the\s+)?(?:equipment\s+)?(?:custodian|steward)\s+(?:of|for)\s+(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+is\s+(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)
_REL_IN_CUSTODY_OF_RE = re.compile(
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+is\s+in\s+the\s+custody\s+of\s+(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})",
    re.I,
)

_LEXICAL_TRANS_VERB_PAT = (
    r"(?P<v>inspected|inspects|inspect|checked|checks|check|examined|examines|examine|"
    r"calibrated|calibrates|calibrate|upgraded|upgrades|upgrade|updated|updates|update|"
    r"approved|approves|approve|rejected|rejects|reject|refused|refuses|refuse|denied|denies|deny|withheld|withholds|withhold|"
    r"proposed|proposes|propose|postponed|postpones|postpone|deferred|defers|defer|delayed|delays|delay|"
    r"cancelled|cancels|cancel|canceled|withdrew|withdraws|withdraw|retracted|retracts|retract|revoked|revokes|revoke|"
    r"stored|stores|store|moved|moves|move|transferred|transfers|transfer|relocated|relocates|relocate|"
    r"placed|places|place|replaced|replaces|replace|installed|installs|install|deployed|deploys|deploy|"
    r"repaired|repairs|repair|fixed|fixes|fix|restored|restores|restore|assigned|assigns|assign|"
    r"supervised|supervises|managed|manages|operated|operates|operate|controlled|controls|control|owned|owns|own|held|holds|hold|authorized|authorizes|authorize|permitted|permits|permit|"
    r"audited|audits|audit|serviced|services|verified|verifies|verify|validated|validates|validate|"
    r"counted|counts|count|sold|sells|sell|bought|buys|buy|purchased|purchases|purchase|"
    r"packed|packs|pack|granted|grants|grant|borrowed|borrows|borrow|lent|lends|lend|loaned|loans|loan|"
    r"sent|sends|send|forwarded|forwards|forward|dispatched|dispatches|dispatch|supplied|supplies|supply|"
    r"gave|gives|give|given|handed|hands|hand|issued|issues|issue|received|receives|receive|obtained|obtains|obtain|accepted|accepts|accept|took|takes|take|"
    r"found|finds|find|discovered|discovers|discover|detected|detects|detect|caused|causes|cause|triggered|triggers|trigger|destroyed|destroys|destroy|"
    r"prevented|prevents|prevent|averted|averts|avert|halted|halts|halt|stopped|stops|stop|blocked|blocks|block|enabled|enables|enable|"
    r"preceded|precedes|precede|followed|follows|follow|succeeded|succeeds|succeed|superseded|supersedes|supersede|"
    r"required|requires|require|supported|supports|support|affected|affects|affect|governed|governs|govern|overrode|overrides|override|"
    r"contained|contains|contain|included|includes|include|excluded|excludes|exclude|"
    r"shipped|ships|ship|delivered|delivers|deliver|"
    r"[a-z]{3,}ed)"
)

_NON_LEXICAL_ED_WORDS = frozenset({
    "need", "needed", "used", "based", "named", "called", "related", "associated",
    "listed", "noted", "stated", "reported", "recorded", "established", "measured",
})

_ACTIVE_AUX_PREFIX_PAT = (
    r"(?:(?:did\s+not|does\s+not|do\s+not|never|"
    r"(?:might|could|may|would|should|must)\s+(?:not\s+)?have|"
    r"(?:has|have|had|need|needs|needed|ought)\s+(?:not\s+)?to|"
    r"(?:has|have|had)(?:\s+(?:not(?:\s+yet)?|never|already|just))?|"
    r"(?:is|are|was|were)\s+(?:not\s+)?(?:able|unable|going|scheduled|slated|planned|due|trying|attempting|"
    r"required|obligated|obliged|mandated|supposed|expected|instructed|ordered)\s+to|"
    r"(?:tried|tries|attempted|attempts|sought|endeavored|plans?|planned|intends?|intended|wants?|wanted|decided|"
    r"failed|fails|neglected|omitted|forgot|refused|refuses|declined|started|began|commenced|resumed|continue[sd]?)\s+to|"
    r"(?:usually|typically|normally|habitually|generally|routinely|ordinarily|customarily)|"
    r"tends?\s+to|tended\s+to|"
    r"may|might|could|would|can|cannot|will(?:\s+not)?|shall(?:\s+not)?|should(?:\s+not)?|must(?:\s+not)?)\s+)?"
)
_PASSIVE_MEDIAL_ADV_PAT = (
    r"(?:\s+(?:previously|formerly|earlier|currently|presently|already|also|recently|subsequently|"
    r"temporarily|permanently|partially|fully|completely|solely|only|all|both))?"
)
_PASSIVE_AUX_PAT = (
    r"(?:(?:is|are|was|were|remains?)(?:\s+(?:not(?:\s+yet)?|never))?" + _PASSIVE_MEDIAL_ADV_PAT + r"(?:\s+being)?|"
    r"(?:has|have|had)(?:\s+(?:not(?:\s+yet)?|never))?" + _PASSIVE_MEDIAL_ADV_PAT + r"\s+been" + _PASSIVE_MEDIAL_ADV_PAT + r"|"
    r"(?:can|could|will|would|may|might|must|shall|should)(?:\s+not)?\s+be" + _PASSIVE_MEDIAL_ADV_PAT + r")"
)

_TELIC_PROGRESSIVE_PARTICIPLES = frozenset({
    "inspecting", "examining", "checking", "approving", "authorizing", "permitting",
    "rejecting", "refusing", "denying", "cancelling", "canceling", "withdrawing",
    "retracting", "revoking", "calibrating", "upgrading", "updating", "repairing",
    "fixing", "restoring", "moving", "transferring", "relocating", "placing",
    "replacing", "installing", "deploying", "auditing", "servicing", "verifying",
    "validating", "counting", "selling", "buying", "purchasing", "packing",
    "granting", "borrowing", "lending", "loaning", "sending", "forwarding",
    "dispatching", "giving", "handing", "issuing", "assigning", "receiving",
    "obtaining", "taking", "shipping", "delivering", "completing", "performing",
    "conducting", "executing", "building", "constructing", "assembling",
    "disassembling", "draining", "filling", "loading", "unloading", "cleaning",
    "testing", "processing",
})
_REL_PROGRESSIVE_TRANS_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    r"(?:am|is|are|was|were|continue[sd]?(?:\s+to\s+be)?|keeps?|kept)\s+"
    r"(?:(?:not\s+)?(?:currently|presently|actively|still|now)\s+|not\s+)?"
    r"(?P<v>" + "|".join(sorted(_TELIC_PROGRESSIVE_PARTICIPLES, key=len, reverse=True)) + r")\s+"
    r"(?!\b(?:out|in|on|at|for|by|from|to|with|into|onto|up|down|off|over|that)\b)"
    r"(?P<b>(?:his|her|their|its)\s+[A-Za-z0-9][\w'-]*|[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|to|from|with|for|and|by|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_PASSIVE_PROGRESSIVE_RE = re.compile(
    r"\b(?:is|are|was|were)\s+(?:(?:not\s+)?(?:currently|presently|actively|still|now)\s+|not\s+)?being\s+[a-z]{3,}ed\b",
    re.I,
)
_REL_INTRANS_CHANGE_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+(?:of\s+)?[A-Za-z0-9][\w'-]*){0,5}?)\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + r"(?P<cv>increased|increases|increase|rose|rises|rise|grew|grows|grow|climbed|climbs|climb|"
    r"decreased|decreases|decrease|dropped|drops|drop|fell|falls|fall|declined|declines|decline|"
    r"shrank|shrinks|shrink)\b"
    r"(?=\s+(?:from|to|by|in|at|on|between|over|during|after|before)\b|[.,;|\n]|$)",
    re.I,
)

_REL_ACTION_OF_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,5})\s+"
    r"(?P<mode>completed|conducted|performed|executed|finished|approved|authorized|permitted|proposed|requested|postponed|deferred|delayed|withheld|halted|cancelled|canceled|rejected)\s+"
    r"(?:(?:an?|the|[a-z][\w-]*)\s+)?(?P<v>" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+of\s+"
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})(?=\s+(?:in|at|on|to|from|with|and|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_REL_GERUND_COMPLEMENT_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,5})\s+"
    r"(?P<mode>proposed|completed|finished|postponed|deferred|cancelled|canceled|approved|authorized|rejected|avoided|delayed|denied|reported|confirmed|admitted|"
    r"stopped|halted|ceased|quit|abandoned|discontinued|suspended|paused|interrupted|started|began|commenced|resumed)\s+"
    r"(?P<v>[a-z]{3,}ing)\s+"
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})(?=\s+(?:in|at|on|to|from|with|and|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_REL_PASSIVE_ACTION_OF_RE = re.compile(
    r"(?:the\s+|an?\s+)?(?P<v>" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+of\s+"
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+"
    + _PASSIVE_AUX_PAT + r"\s+"
    r"(?P<st>completed|conducted|performed|executed|finished|postponed|deferred|delayed|cancelled|canceled|aborted|withdrawn|retracted|revoked|voided|approved|authorized|permitted|rejected|refused|denied|withheld|pending)"
    r"(?:\s+by\s+(?P<a>[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:on|in|at|to|from|with|for|and|but|before|after|during)\b)[A-Za-z0-9][\w'-]*){0,4}))?",
    re.I,
)
_REL_PREPOSITIONAL_BINARY_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + r"(?P<pv>depends\s+on|depended\s+on|depend\s+on|relies\s+on|relied\s+on|rely\s+on|hinges\s+on|hinged\s+on|hinge\s+on|rests\s+on|rested\s+on|"
    r"(?:is|are|was|were)\s+(?:dependent|reliant)\s+on|"
    r"leads\s+to|led\s+to|lead\s+to|results\s+in|resulted\s+in|result\s+in|contributes\s+to|contributed\s+to|"
    r"results\s+from|resulted\s+from|result\s+from|stems\s+from|stemmed\s+from|stem\s+from|derives\s+from|derived\s+from|derive\s+from|"
    r"connects\s+to|connected\s+to|connect\s+to|links\s+to|linked\s+to|feeds\s+into|fed\s+into|flows\s+into|flowed\s+into|drains\s+into|drained\s+into|"
    r"routes\s+to|routed\s+to|points\s+to|pointed\s+to|reports\s+to|reported\s+to)\s+"
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|with|for|and|before|after|during)\b|[.,;|\n]|$)",
    re.I,
)
_REL_ACTIVE_TRANS_RE = re.compile(
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,5}?)\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + _LEXICAL_TRANS_VERB_PAT
    + r"\s+(?!\b(?:out|in|on|at|for|by|from|to|with|into|onto|up|down|off|over|that)\b)"
    r"(?P<b>(?:his|her|their|its)\s+[A-Za-z0-9][\w'-]*|[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|to|from|with|for|and|by|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_PASSIVE_BY_AGENT_PAT = (
    r"(?P<a>[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:on|in|at|from|to|with|for|until|since|during|"
    r"and\s+(?:is|was|were|has|have|had|not|never|remains|cannot|will)|but|before|after|while|when|because|which|that)\b)[A-Za-z0-9][\w'-]*){0,5})"
)
_REL_PASSIVE_TRANS_RE = re.compile(
    r"(?P<b>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    + _PASSIVE_AUX_PAT + r"\s+"
    + _LEXICAL_TRANS_VERB_PAT
    + r"(?:(?:\s+(?:on|in|at|to|from|into|onto|with|for|until|since|during)\s+[^.,;|\n]+?)?\s+by\s+"
    + _PASSIVE_BY_AGENT_PAT
    + r"|(?:\s+(?:in|at|to|from)\s+[^.,;|\n]+?)?)"
    + r"(?=[.,;|\n]|$|\s+(?:on|in|at|from|to|with|for|until|since|during|and|but|before|after)\b)",
    re.I,
)

_SEND_VERBS_PAT = (
    r"(?:sent|sends|send|forwarded|forwards|forward|dispatched|dispatches|dispatch|supplied|supplies|supply|"
    r"gave|gives|give|given|handed|hands|hand|lent|lends|lend|loaned|loans|loan|"
    r"delivered|delivers|deliver|shipped|ships|ship|issued|issues|issue|granted|grants|grant|"
    r"assigned|assigns|assign|transferred|transfers|transfer|sold|sells|sell)"
)
_RECV_VERBS_PAT = (
    r"(?:received|receives|receive|obtained|obtains|obtain|accepted|accepts|accept|borrowed|borrows|borrow|"
    r"bought|buys|buy|purchased|purchases|purchase|took|takes|take)"
)
_TRANSFER_TO_ACTIVE_RE = re.compile(
    r"(?P<src>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + r"(?P<tv>" + _SEND_VERBS_PAT + r")\s+"
    r"(?P<thm>(?!from\b)[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:from|to)\b)[A-Za-z0-9][\w'-]*){0,3}?)\s+to\s+"
    r"(?P<dst>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|with|for|and|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_TRANSFER_FROM_ACTIVE_RE = re.compile(
    r"(?P<dst>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + r"(?P<tv>" + _RECV_VERBS_PAT + r")\s+"
    r"(?P<thm>[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:from|to)\b)[A-Za-z0-9][\w'-]*){0,3}?)\s+from\s+"
    r"(?P<src>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|with|for|and|before|after)\b|[.,;|\n]|$)",
    re.I,
)
_ENDPOINT_STOP_PREP_PAT = r"(?:in|at|on|by|with|for|and|before|after|during|to|from|into|onto|under|over)"
_FROM_TO_ENDPOINT_RE = re.compile(
    r"\bfrom\s+(?P<orig>[A-Za-z0-9][\w.-]*(?:\s+(?!\b" + _ENDPOINT_STOP_PREP_PAT + r"\b)[A-Za-z0-9][\w.-]*){0,3}?)\s+to\s+"
    r"(?P<dest>[A-Za-z0-9][\w.-]*(?:\s+(?!\b" + _ENDPOINT_STOP_PREP_PAT + r"\b)[A-Za-z0-9][\w.-]*){0,3})"
    r"(?=\s+" + _ENDPOINT_STOP_PREP_PAT + r"\b|[.,;|\n]|$)",
    re.I,
)

_REPORTING_THAT_RE = re.compile(
    r"^(?P<m_subj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    r"(?P<m_neg>(?:did\s+not|does\s+not|do\s+not|has\s+not|have\s+not|had\s+not|never)\s+)?"
    r"(?:(?P<m_verb_dir>told|tell|tells|informed|inform|informs|notified|notify|notifies|"
    r"warned|warn|warns|advised|advise|advises|reminded|remind|reminds|assured|assure|assures)\s+"
    r"(?P<m_recip_dir>[A-Za-z0-9][\w'-]*(?:\s+(?!that\b)[A-Za-z0-9][\w'-]*){0,3}?)|"
    r"(?P<m_verb>said|say|says|stated|state|states|reported|report|reports|claimed|claim|claims|"
    r"alleged|allege|alleges|noted|note|notes|confirmed|confirm|confirms|verified|verify|verifies|"
    r"announced|announce|announces|denied|deny|denies|wrote|write|writes|explained|explain|explains|"
    r"mentioned|mention|mentions)(?:\s+to\s+(?P<m_recip_to>[A-Za-z0-9][\w'-]*(?:\s+(?!that\b)[A-Za-z0-9][\w'-]*){0,3}?))?)"
    r"\s+that\s+(?P<emb>.+)$",
    re.I,
)

_PURPOSE_BLOCKING_VERBS = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "has", "have", "had",
    "going", "able", "unable", "scheduled", "slated", "planned", "due", "expected", "supposed",
    "allowed", "permitted", "authorized", "forbidden", "prohibited", "required", "obligated", "obliged", "mandated", "forced", "compelled",
    "tried", "tries", "try", "trying", "attempted", "attempts", "attempt", "attempting",
    "sought", "seeks", "seek", "failed", "fails", "fail", "neglected", "omitted", "forgot", "refused", "refuses", "refuse",
    "declined", "decided", "agreed", "promised", "tends", "tended", "tend", "used", "ought",
    "needs", "needed", "need", "wants", "wanted", "want", "asked", "told", "ordered", "instructed", "assigned",
    "started", "began", "commenced", "resumed",
})
_PURPOSE_BASE_VERBS = frozenset(set(_BASE_VERB_TO_PAST.keys()) | {
    "avoid", "reduce", "eliminate", "ensure", "maintain", "protect", "limit",
    "minimize", "maximize", "allow", "preserve", "keep", "lower", "raise",
    "cool", "heat", "stabilize", "clear", "relieve", "contain", "mitigate",
    "detect", "test", "monitor", "track", "support", "secure", "isolate", "drain", "vent",
})
_PURPOSE_INFINITIVE_SPLIT_RE = re.compile(
    r"^(?P<main>.+?\b(?P<mv>[A-Za-z]{3,})\s+(?P<mobj>(?:(?:the|an?|his|her|their|its)\s+)?[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:in\s+order|so\s+as|to)\b)[A-Za-z0-9][\w'-]*){0,4}))"
    r"\s+(?:(?:in\s+order|so\s+as)\s+)?to\s+(?P<pv>[a-z]{3,})\s+(?P<pobj>[^.,;|\n]+?)(?=[.,;|\n]|$)"
)

_CONVERSE_COMP_MAP: dict[str, tuple[str, int]] = {
    "heavier": ("mass", 1), "lighter": ("mass", -1),
    "larger": ("size", 1), "bigger": ("size", 1), "smaller": ("size", -1),
    "higher": ("level", 1), "greater": ("level", 1), "lower": ("level", -1), "lesser": ("level", -1),
    "faster": ("speed", 1), "quicker": ("speed", 1), "slower": ("speed", -1),
    "longer": ("length", 1), "shorter": ("length", -1),
    "wider": ("width", 1), "broader": ("width", 1), "narrower": ("width", -1),
    "deeper": ("depth", 1), "shallower": ("depth", -1),
    "thicker": ("thickness", 1), "thinner": ("thickness", -1),
    "hotter": ("temp", 1), "warmer": ("temp", 1), "colder": ("temp", -1), "cooler": ("temp", -1),
    "stronger": ("strength", 1), "weaker": ("strength", -1),
    "older": ("age", 1), "elder": ("age", 1), "newer": ("age", -1), "younger": ("age", -1),
    "earlier": ("time", -1), "sooner": ("time", -1), "later": ("time", 1),
    "taller": ("height", 1),
    "louder": ("sound", 1), "quieter": ("sound", -1),
    "brighter": ("bright", 1), "dimmer": ("bright", -1),
}
_NON_COMP_ER_WORDS = frozenset({
    "other", "another", "rather", "whether", "either", "neither", "never", "ever", "over", "under", "after",
})
_ENTITY_COMPARATIVE_RE = re.compile(
    r"(?P<lhs>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    r"(?P<pred>is|are|was|were|remains?|weighs?|weighed|costs?|cost|measures?|measured|lasts?|lasted|takes?|took|holds?|held|carries|carried|produces?|produced|consumes?|consumed|runs?|ran|operates?|operated)\s+"
    r"(?:(?P<delta>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)\s+)?"
    r"(?:(?P<mod>more|less)\s+(?P<madj>[a-z]{3,})\s+than|(?P<cadj>[a-z]{3,}er|more|less|fewer)\s+than)\s+"
    r"(?P<rhs>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|with|for|and|before|after|during)\b|[.,;|\n]|$)",
    re.I,
)
_SPATIAL_CONVERSE_MAP: dict[str, tuple[str, int]] = {
    "left": ("spatial_lr", 1),
    "right": ("spatial_lr", -1),
    "north": ("spatial_ns", 1),
    "south": ("spatial_ns", -1),
    "east": ("spatial_ew", 1),
    "west": ("spatial_ew", -1),
    "above": ("spatial_vert", 1),
    "atop": ("spatial_vert", 1),
    "below": ("spatial_vert", -1),
    "beneath": ("spatial_vert", -1),
    "underneath": ("spatial_vert", -1),
    "in front of": ("spatial_fb", 1),
    "ahead of": ("spatial_fb", 1),
    "behind": ("spatial_fb", -1),
    "in back of": ("spatial_fb", -1),
}
_SPATIAL_CONVERSE_RE = re.compile(
    r"(?P<lhs>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4}?)\s+"
    r"(?:is|are|was|were|remains?|lies?|lay|sits?|sat|stands?|stood|"
    r"(?:is|are|was|were)\s+(?:located|positioned|situated|mounted|placed))\s+"
    r"(?:(?:to\s+the\s+|due\s+)?(?P<dir>left|right|north|south|east|west)\s+of|"
    r"(?P<vrel>in\s+front\s+of|in\s+back\s+of|ahead\s+of|behind|above|atop|below|beneath|underneath))\s+"
    r"(?P<rhs>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})"
    r"(?=\s+(?:in|at|on|with|for|and|before|after|during)\b|[.,;|\n]|$)",
    re.I,
)


def _split_purpose_adjunct(cl_canon: str) -> tuple[str, frozenset[str], frozenset[str]]:
    """Separate `<MainClause> [in order] to <BaseVerb> <Obj>` into `(main_clause, purpose_preds, purpose_stems)`."""
    m = _PURPOSE_INFINITIVE_SPLIT_RE.match(cl_canon.strip())
    if not m:
        return cl_canon, frozenset(), frozenset()
    mv = m.group("mv").casefold()
    pv = m.group("pv")
    if mv in _PURPOSE_BLOCKING_VERBS or pv not in _PURPOSE_BASE_VERBS:
        return cl_canon, frozenset(), frozenset()
    p_pred = _canonical_stem(pv)
    p_stems = frozenset({p_pred} | _content_stems(m.group("pobj")))
    return m.group("main").strip(), frozenset({p_pred}), p_stems


def _transfer_family(verb_word: str) -> str:
    vl = verb_word.casefold()
    if vl.startswith(("lend", "lent", "loan", "borrow")):
        return "loan"
    if vl.startswith(("sell", "sold", "buy", "bought", "purchas")):
        return "sale"
    if vl.startswith(("assign",)):
        return "assign"
    if vl.startswith((
        "give", "gave", "hand", "send", "sent", "forward", "dispatch", "suppl",
        "deliver", "ship", "transfer", "issu", "grant", "receiv", "obtain", "accept",
    )):
        return "transfer_possess"
    return _canonical_stem(vl)


def _canonical_stem(word: str) -> str:
    w = word.casefold()
    if w in _PARAPHRASE_STEM_MAP:
        return _PARAPHRASE_STEM_MAP[w]
    if any(ch.isdigit() for ch in w) or ("-" in w and re.search(r"-[a-z0-9]{1,4}$", w)):
        return w
    if w.endswith("ing") and len(w) >= 6:
        base = w[:-3]
        if base in _PARAPHRASE_STEM_MAP:
            return _PARAPHRASE_STEM_MAP[base]
        if (base + "e") in _PARAPHRASE_STEM_MAP:
            return _PARAPHRASE_STEM_MAP[base + "e"]
        undoubled = re.sub(r"([bdgmnprt])\1$", r"\1", base)
        if undoubled != base:
            if undoubled in _PARAPHRASE_STEM_MAP:
                return _PARAPHRASE_STEM_MAP[undoubled]
            return undoubled[:5]
        return base[:5]
    if w.endswith("ed") and len(w) >= 5:
        base = w[:-2]
        if base in _PARAPHRASE_STEM_MAP:
            return _PARAPHRASE_STEM_MAP[base]
        if w[:-1] in _PARAPHRASE_STEM_MAP:
            return _PARAPHRASE_STEM_MAP[w[:-1]]
        undoubled = re.sub(r"([bdgmnprt])\1$", r"\1", base)
        if undoubled != base:
            if undoubled in _PARAPHRASE_STEM_MAP:
                return _PARAPHRASE_STEM_MAP[undoubled]
            return undoubled[:5]
        return base[:5] if len(base) >= 5 else base
    if len(w) >= 6:
        return w[:5]
    return w


def _content_stems(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.casefold())
    stems: set[str] = set()
    for w in words:
        if w in _CLAIM_STOPWORDS or (len(w) <= 1 and not w.isdigit()):
            continue
        stems.add(_canonical_stem(w))
    return stems


EntitySet = frozenset[tuple[str, ...]]
_UNSPEC_ENTITY: EntitySet = frozenset({("__unspecified__",)})


def _single_entity_tuple(sub_phrase: str) -> tuple[str, ...]:
    cleaned = sub_phrase.strip()
    while True:
        nxt = _RELATION_ROLE_TITLE_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = re.split(r"\b(?:in|at|on|to|from|by|with|for|during|after|before|until|since|through)\b", cleaned, maxsplit=1, flags=re.I)[0].strip()
    cleaned = re.sub(r"\bevery\b", "all", cleaned, flags=re.I)
    cl_low = cleaned.casefold()
    if cl_low in ("she", "her", "herself"):
        return ("__pron_fem__",)
    if cl_low in ("he", "him", "himself"):
        return ("__pron_masc__",)
    if cl_low in ("they", "them", "themselves"):
        return ("__pron_pl__",)
    if cl_low in ("it", "its", "this", "that", "which", "who", ""):
        return ()
    toks = sorted(_content_stems(cleaned) - _FRAMING_FILLER_STEMS)
    return tuple(toks)


def _entity_role_tokens(phrase: str) -> EntitySet:
    """Parse a noun phrase into a set of entity tuples (preserving multi-word names while splitting conjoined NPs)."""
    raw = phrase.strip()
    raw = re.split(r"\b(?:in|at|on|to|from|by|with|for|during|after|before|until|since|through)\b", raw, maxsplit=1, flags=re.I)[0].strip()
    parts = [p.strip() for p in re.split(r"\s*(?:,\s*(?:and\s+)?|\band\b)\s*", raw, flags=re.I) if p.strip()]
    ents: list[tuple[str, ...]] = []
    for p in parts:
        tup = _single_entity_tuple(p)
        if tup:
            ents.append(tup)
    return frozenset(ents)


def _single_tuple_match(tp: tuple[str, ...], tg: tuple[str, ...], caps_stems: frozenset[str] = frozenset()) -> bool:
    if tp == tg:
        return True
    sp, sg = set(tp), set(tg)
    if not (sp & sg):
        return False
    # Conflicting distinguishing tokens (e.g. `("clara", "lind")` vs `("clara", "soren")`, or `("room", "3")` vs `("room", "8")`) NEVER match
    if (sp - sg) and (sg - sp):
        return False
    p_ids = {t for t in sp if re.fullmatch(r"[a-z]+-\d{1,6}", t)}
    g_ids = {t for t in sg if re.fullmatch(r"[a-z]+-\d{1,6}", t)}
    if (p_ids or g_ids) and p_ids != g_ids:
        return False
    if caps_stems:
        pc, gc = sp - caps_stems, sg - caps_stems
        if pc and gc and not (pc & gc):
            return False
    return True


def _entities_match(pa: EntitySet, ga: EntitySet, caps_stems: frozenset[str] = frozenset()) -> bool:
    if pa == ga:
        return True
    if pa == _UNSPEC_ENTITY or ga == _UNSPEC_ENTITY:
        return False
    if not pa or not ga or len(pa) != len(ga):
        return False
    rem_g = list(ga)
    for tp in pa:
        idx = next((k for k, tg in enumerate(rem_g) if _single_tuple_match(tp, tg, caps_stems)), -1)
        if idx < 0:
            return False
        rem_g.pop(idx)
    return True


def _entities_flat_tokens(es: EntitySet) -> frozenset[str]:
    return frozenset(t for tup in es for t in tup if not t.startswith("__"))


def _parse_reporting_clause(m_rep: re.Match[str]) -> tuple[str, EntitySet, EntitySet, bool, str]:
    """Return `(m_pred, speaker_entities, addressee_entities, m_neg, m_verb_word)` for a `_REPORTING_THAT_RE` match."""
    m_act = _entity_role_tokens(m_rep.group("m_subj"))
    raw_recip = m_rep.group("m_recip_dir") or m_rep.group("m_recip_to")
    m_recip = _entity_role_tokens(raw_recip) if raw_recip else frozenset()
    m_neg = bool(m_rep.group("m_neg"))
    m_vw = (m_rep.group("m_verb_dir") or m_rep.group("m_verb") or "said").casefold()
    m_pred = "say" if m_vw.startswith("den") and not m_neg else _canonical_stem(m_vw)
    return m_pred, m_act, m_recip, m_neg, m_vw


def _extract_ownership_map(text: str) -> dict[EntitySet, list[tuple[str, EntitySet]]]:
    """Map owner entity set -> [(head_type_stem, owned_entity_set)] across a passage."""
    canon = _canonicalize_claim_text(text or "")
    owners: dict[EntitySet, list[tuple[str, EntitySet]]] = {}
    for cl in re.split(r"(?<=[.!?])\s+|\n+|;\s+", canon):
        for pat in (_REL_ACTIVE_OWN_RE, _REL_PASSIVE_OWN_RE):
            for m in pat.finditer(cl):
                a = _entity_role_tokens(m.group("a"))
                b_raw = m.group("b").strip()
                b = _entity_role_tokens(b_raw)
                if a and b:
                    type_guess = re.split(r"[-\s]+", b_raw.casefold())[0]
                    owners.setdefault(a, []).append((_canonical_stem(type_guess), b))
    return owners


def _resolve_possessive_patient(
    agent: EntitySet,
    raw_b: str,
    owners: dict[EntitySet, list[tuple[str, EntitySet]]],
) -> EntitySet:
    m_poss = re.match(r"^(?:his|her|their|its)\s+([A-Za-z0-9][\w-]*)$", raw_b.strip(), flags=re.I)
    if m_poss and agent and agent != _UNSPEC_ENTITY:
        head_stem = _canonical_stem(m_poss.group(1).casefold())
        raw_head = m_poss.group(1).casefold()
        for ow_ent, owned_list in owners.items():
            if _entities_match(ow_ent, agent):
                matching = [
                    ob for t_stem, ob in owned_list
                    if t_stem == head_stem or any(tok.startswith(raw_head + "-") for tok in _entities_flat_tokens(ob))
                ]
                if len(matching) == 1:
                    return matching[0]
    return _entity_role_tokens(raw_b)


def _extract_clause_transfer_and_endpoints(
    clause_canon: str,
) -> tuple[list[tuple[str, EntitySet, EntitySet, EntitySet]], EntitySet, EntitySet]:
    """Extract `(transfer_family, source_actor, recipient_actor, theme)` plus `(origins, destinations)`."""
    cl = clause_canon.strip()
    m_rep = _REPORTING_THAT_RE.match(cl)
    if m_rep:
        cl = m_rep.group("emb").strip()
    transfers: list[tuple[str, EntitySet, EntitySet, EntitySet]] = []
    for m in _TRANSFER_TO_ACTIVE_RE.finditer(cl):
        src = _entity_role_tokens(m.group("src"))
        dst = _entity_role_tokens(m.group("dst"))
        thm = _entity_role_tokens(m.group("thm"))
        if src and dst and thm:
            transfers.append((_transfer_family(m.group("tv")), src, dst, thm))
    for m in _TRANSFER_FROM_ACTIVE_RE.finditer(cl):
        src = _entity_role_tokens(m.group("src"))
        dst = _entity_role_tokens(m.group("dst"))
        thm = _entity_role_tokens(m.group("thm"))
        if src and dst and thm:
            transfers.append((_transfer_family(m.group("tv")), src, dst, thm))

    orig_list: list[tuple[str, ...]] = []
    dest_list: list[tuple[str, ...]] = []
    for m in _FROM_TO_ENDPOINT_RE.finditer(cl):
        o_ent = _entity_role_tokens(m.group("orig"))
        d_ent = _entity_role_tokens(m.group("dest"))
        orig_list.extend(o_ent)
        dest_list.extend(d_ent)
    return transfers, frozenset(orig_list), frozenset(dest_list)


def _extract_entity_comparatives(
    clause_canon: str,
) -> frozenset[tuple[str, EntitySet, EntitySet, str]]:
    """Extract canonical `(dimension, greater_entity, lesser_entity, delta_qty)` relations."""
    cl = clause_canon.strip()
    m_rep = _REPORTING_THAT_RE.match(cl)
    if m_rep:
        cl = m_rep.group("emb").strip()
    out: set[tuple[str, EntitySet, EntitySet, str]] = set()
    for m in _ENTITY_COMPARATIVE_RE.finditer(cl):
        rhs_raw = m.group("rhs").strip()
        if re.match(r"^-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]*)?$", rhs_raw, flags=re.I):
            continue
        lhs = _entity_role_tokens(m.group("lhs"))
        rhs = _entity_role_tokens(rhs_raw)
        if not lhs or not rhs:
            continue
        delta_norm = ""
        if m.group("delta"):
            d_parts = m.group("delta").casefold().split()
            if len(d_parts) == 2 and d_parts[1] not in _NON_UNIT_WORDS:
                delta_norm = f"{d_parts[0]} {_singularize_unit_stem(d_parts[1])}"
            elif d_parts:
                delta_norm = d_parts[0]
        if m.group("mod") and m.group("madj"):
            sign = 1 if m.group("mod").casefold() == "more" else -1
            dim = f"adj_{_canonical_stem(m.group('madj').casefold())}"
        else:
            cadj_low = m.group("cadj").casefold()
            if cadj_low in _NON_COMP_ER_WORDS:
                continue
            if cadj_low in _CONVERSE_COMP_MAP:
                dim, sign = _CONVERSE_COMP_MAP[cadj_low]
            elif cadj_low in ("more", "less", "fewer"):
                sign = 1 if cadj_low == "more" else -1
                pv = m.group("pred").casefold()
                if pv.startswith("weigh"):
                    dim = "mass"
                elif pv.startswith("cost"):
                    dim = "cost"
                elif pv.startswith(("last", "take", "took")):
                    dim = "duration"
                elif pv.startswith("measur"):
                    dim = "measure"
                elif pv.startswith(("hold", "held")):
                    dim = "capacity"
                else:
                    dim = _canonical_stem(pv)
            else:
                dim, sign = f"er_{_canonical_stem(cadj_low)}", 1
        gt_ent, lt_ent = (lhs, rhs) if sign > 0 else (rhs, lhs)
        out.add((dim, gt_ent, lt_ent, delta_norm))
    for m in _SPATIAL_CONVERSE_RE.finditer(cl):
        rhs_raw = m.group("rhs").strip()
        if re.match(r"^-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]*)?$", rhs_raw, flags=re.I):
            continue
        lhs = _entity_role_tokens(m.group("lhs"))
        rhs = _entity_role_tokens(rhs_raw)
        if not lhs or not rhs:
            continue
        rel_key = " ".join((m.group("dir") or m.group("vrel") or "").casefold().split())
        if rel_key not in _SPATIAL_CONVERSE_MAP:
            continue
        dim, sign = _SPATIAL_CONVERSE_MAP[rel_key]
        gt_ent, lt_ent = (lhs, rhs) if sign > 0 else (rhs, lhs)
        out.add((dim, gt_ent, lt_ent, ""))
    return frozenset(out)


def _extract_clause_frames(
    clause_canon: str,
    owners: dict[EntitySet, list[tuple[str, EntitySet]]] | None = None,
) -> list[tuple[str, EntitySet, EntitySet]]:
    """Extract voice-normalized (predicate, agent_or_subject, patient_or_object) frames from one clause."""
    owners = owners or {}
    frames: list[tuple[str, EntitySet, EntitySet]] = []
    cl = re.sub(r"^\s*(?:if|unless|when|while|because|although|after|before)\s+", "", clause_canon.strip(), flags=re.I)
    cl = re.sub(
        r"^\s*(?:on|in|at)\s+(?:\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}),?\s+",
        "",
        cl,
        flags=re.I,
    )
    m_rep = _REPORTING_THAT_RE.match(cl)
    if m_rep:
        m_pred, m_act, m_recip, _, _ = _parse_reporting_clause(m_rep)
        emb_frames = _extract_clause_frames(m_rep.group("emb"), owners)
        if m_act and m_recip:
            comm_key = "comm_tell" if m_pred in ("say", "tell") else f"comm_{m_pred}"
            frames.append((comm_key, m_act, m_recip))
        elif m_act:
            frames.append((m_pred, m_act, frozenset({("__clause__",)})))
        frames.extend(emb_frames)
        return frames

    cl, _, _ = _split_purpose_adjunct(cl)
    matched_special = False

    for m in _REL_PROGRESSIVE_TRANS_RE.finditer(cl):
        a = _entity_role_tokens(m.group("a"))
        b = _resolve_possessive_patient(a, m.group("b"), owners)
        if a and b:
            frames.append((_canonical_stem(m.group("v")), a, b))
            matched_special = True
    for m in _REL_INTRANS_CHANGE_RE.finditer(cl):
        a = _entity_role_tokens(m.group("a"))
        if a:
            frames.append((_canonical_stem(m.group("cv")), a, frozenset({("__intrans__",)})))
            matched_special = True

    for m in _TRANSFER_TO_ACTIVE_RE.finditer(cl):
        src = _entity_role_tokens(m.group("src"))
        dst = _entity_role_tokens(m.group("dst"))
        thm = _resolve_possessive_patient(src, m.group("thm"), owners)
        if src and dst and thm:
            tfam = _transfer_family(m.group("tv"))
            frames.append((f"xfer_{tfam}_src", src, thm))
            frames.append((f"xfer_{tfam}_dst", dst, thm))
            matched_special = True
    for m in _TRANSFER_FROM_ACTIVE_RE.finditer(cl):
        src = _entity_role_tokens(m.group("src"))
        dst = _entity_role_tokens(m.group("dst"))
        thm = _resolve_possessive_patient(dst, m.group("thm"), owners)
        if src and dst and thm:
            tfam = _transfer_family(m.group("tv"))
            frames.append((f"xfer_{tfam}_src", src, thm))
            frames.append((f"xfer_{tfam}_dst", dst, thm))
            matched_special = True
    for m in _REL_ACTIVE_OWN_RE.finditer(cl):
        a, b = _entity_role_tokens(m.group("a")), _entity_role_tokens(m.group("b"))
        if a and b:
            frames.append(("own", a, b))
            matched_special = True
    for m in _REL_PASSIVE_OWN_RE.finditer(cl):
        a, b = _entity_role_tokens(m.group("a")), _entity_role_tokens(m.group("b"))
        if a and b:
            frames.append(("own", a, b))
            matched_special = True
    for pat in (_REL_CUSTODIAN_A_RE, _REL_CUSTODIAN_B_RE, _REL_IN_CUSTODY_OF_RE):
        for m in pat.finditer(cl):
            a, b = _entity_role_tokens(m.group("a")), _entity_role_tokens(m.group("b"))
            if a and b:
                frames.append(("custod", a, b))
                matched_special = True
    for m in _REL_PREPOSITIONAL_BINARY_RE.finditer(cl):
        a = _entity_role_tokens(m.group("a"))
        b = _resolve_possessive_patient(a, m.group("b"), owners)
        if a and b:
            pvl = " ".join(m.group("pv").casefold().split())
            if any(k in pvl for k in ("depend", "reli", "rely", "hing", "rest")):
                frames.append(("depen", a, b))
            elif pvl.endswith("from"):
                frames.append(("cause", b, a))
            elif pvl.startswith(("lead", "led", "result", "contribut")):
                frames.append(("cause", a, b))
            else:
                frames.append((_canonical_stem(pvl.split()[0]), a, b))
            matched_special = True
    for m in _REL_ACTION_OF_RE.finditer(cl):
        a_ent = _entity_role_tokens(m.group("a"))
        b = _resolve_possessive_patient(a_ent, m.group("b"), owners)
        if a_ent and b:
            frames.append((_canonical_stem(m.group("v")), a_ent, b))
            matched_special = True
    for m in _REL_GERUND_COMPLEMENT_RE.finditer(cl):
        a = _entity_role_tokens(m.group("a"))
        b = _resolve_possessive_patient(a, m.group("b"), owners)
        if a and b:
            frames.append((_canonical_stem(m.group("v")), a, b))
            matched_special = True
    for m in _REL_PASSIVE_ACTION_OF_RE.finditer(cl):
        b = _entity_role_tokens(m.group("b"))
        raw_a = m.group("a")
        a = _entity_role_tokens(raw_a) if raw_a else _UNSPEC_ENTITY
        if b and (a or raw_a is None):
            frames.append((_canonical_stem(m.group("v")), a or _UNSPEC_ENTITY, b))
            matched_special = True

    if not matched_special:
        matched_passive_spans: list[tuple[int, int]] = []
        for m in _REL_PASSIVE_TRANS_RE.finditer(cl):
            vw = m.group("v").casefold()
            if vw in _NON_LEXICAL_ED_WORDS:
                continue
            rest_after_v = cl[m.end("v") :]
            if vw in (
                "scheduled", "slated", "planned", "expected", "supposed", "allowed",
                "permitted", "authorized", "required", "obligated", "obliged",
                "mandated", "instructed", "ordered", "forced", "assigned",
            ) and re.match(
                r"^\s+to\s+(?!(?:the|an?|his|her|their|its|room|bay|pier|hangar|vault|chamber|sector|station|locker)\b)[a-z]{3,}\b",
                rest_after_v,
            ):
                continue
            b = _entity_role_tokens(m.group("b"))
            raw_a = m.group("a")
            a = _entity_role_tokens(raw_a) if raw_a else _UNSPEC_ENTITY
            if b and (a or raw_a is None):
                stem_v = _canonical_stem(vw)
                if stem_v == "follo" and a and a != _UNSPEC_ENTITY:
                    frames.append(("prece", b, a))
                else:
                    frames.append((stem_v, a or _UNSPEC_ENTITY, b))
                matched_passive_spans.append(m.span())
        if not matched_passive_spans:
            for m in _REL_ACTIVE_TRANS_RE.finditer(cl):
                vw = m.group("v").casefold()
                if vw in _NON_LEXICAL_ED_WORDS:
                    continue
                a_raw = m.group("a").strip()
                if re.search(r"\b(?:is|was|were|been|be|are|remains|not|never)\b$", a_raw, re.I):
                    continue
                if a_raw.casefold() in ("if", "unless", "whether", "before", "after", "when", "that", "which"):
                    continue
                a = _entity_role_tokens(a_raw)
                b = _resolve_possessive_patient(a, m.group("b"), owners)
                if a and b:
                    stem_v = _canonical_stem(vw)
                    if stem_v == "follo":
                        frames.append(("prece", b, a))
                    else:
                        frames.append((stem_v, a, b))
    return frames


def _extract_relation_frames(text: str) -> list[tuple[str, EntitySet, EntitySet]]:
    """Extract voice-normalized (predicate, agent_or_subject, patient_or_object) frames across text."""
    p_rows, p_prose = _extract_markdown_table_rows(text or "")
    synth_parts: list[str] = [_table_row_to_clause(r) for r in p_rows]
    if p_prose:
        synth_parts.append(p_prose)
    effective_txt = "\n".join(synth_parts) if p_rows else (text or "")
    clauses_raw, _ = _split_clauses_and_temporal_orders(effective_txt)
    owners = _extract_ownership_map(effective_txt)
    frames: list[tuple[str, EntitySet, EntitySet]] = []
    for cl, _ in clauses_raw:
        frames.extend(_extract_clause_frames(cl, owners))
    return frames


def _entity_comparatives_match(
    pc: frozenset[tuple[str, EntitySet, EntitySet, str]],
    gc: frozenset[tuple[str, EntitySet, EntitySet, str]],
) -> bool:
    if not pc and not gc:
        return True
    if len(pc) != len(gc):
        return False
    rem = list(gc)
    for p_dim, p_gt, p_lt, p_del in pc:
        idx = next(
            (
                i for i, (g_dim, g_gt, g_lt, g_del) in enumerate(rem)
                if p_dim == g_dim and p_del == g_del and _entities_match(p_gt, g_gt) and _entities_match(p_lt, g_lt)
            ),
            -1,
        )
        if idx < 0:
            return False
        rem.pop(idx)
    return True


def _check_relation_frame_conflicts(pred_txt: str, gold_txt: str) -> str | None:
    """Return a critical reason string if pred reverses, swaps, or invents directional relation roles vs gold."""
    # Check transfer roles (`A sent/lent/gave X to B` vs `B sent/lent/gave X to A`), entity comparatives, & `from X to Y` endpoints first
    p_clauses, _ = _split_clauses_and_temporal_orders(pred_txt or "")
    g_clauses, _ = _split_clauses_and_temporal_orders(gold_txt or "")
    p_transfers: list[tuple[str, EntitySet, EntitySet, EntitySet]] = []
    g_transfers: list[tuple[str, EntitySet, EntitySet, EntitySet]] = []
    p_endpoints: list[tuple[EntitySet, EntitySet]] = []
    g_endpoints: list[tuple[EntitySet, EntitySet]] = []
    p_ecomps: list[tuple[str, EntitySet, EntitySet, str]] = []
    g_ecomps: list[tuple[str, EntitySet, EntitySet, str]] = []
    for cl, _ in p_clauses:
        tr, o_e, d_e = _extract_clause_transfer_and_endpoints(cl)
        p_transfers.extend(tr)
        if o_e or d_e:
            p_endpoints.append((o_e, d_e))
        p_ecomps.extend(_extract_entity_comparatives(cl))
    for cl, _ in g_clauses:
        tr, o_e, d_e = _extract_clause_transfer_and_endpoints(cl)
        g_transfers.extend(tr)
        if o_e or d_e:
            g_endpoints.append((o_e, d_e))
        g_ecomps.extend(_extract_entity_comparatives(cl))

    if p_ecomps and g_ecomps:
        for p_dim, p_gt, p_lt, p_del in p_ecomps:
            same_dim = [(g_gt, g_lt, g_del) for g_dim, g_gt, g_lt, g_del in g_ecomps if g_dim == p_dim]
            if same_dim and not any(
                _entities_match(p_gt, g_gt) and _entities_match(p_lt, g_lt) and p_del == g_del
                for g_gt, g_lt, g_del in same_dim
            ):
                if any(_entities_match(p_gt, g_lt) and _entities_match(p_lt, g_gt) for g_gt, g_lt, _ in same_dim):
                    return "comparative_direction_reversal"
                return "comparative_entity_or_delta_mismatch"

    if p_transfers and g_transfers:
        for pk, ps, pd, pt in p_transfers:
            same_tk = [(gs, gd, gt) for gk, gs, gd, gt in g_transfers if gk == pk and _entities_match(pt, gt)]
            if same_tk and not any(_entities_match(ps, gs) and _entities_match(pd, gd) for gs, gd, _ in same_tk):
                if any(_entities_match(ps, gd) and _entities_match(pd, gs) for gs, gd, _ in same_tk):
                    return "relational_role_reversal"
                return "transfer_sender_or_recipient_mismatch"

    if p_endpoints and g_endpoints:
        for po, pd in p_endpoints:
            if not any(_entities_match(po, go) and _entities_match(pd, gd) for go, gd in g_endpoints):
                if any(_entities_match(po, gd) and _entities_match(pd, go) for go, gd in g_endpoints):
                    return "origin_destination_reversal"
                return "origin_destination_mismatch"

    g_frames = _extract_relation_frames(gold_txt)
    p_frames = _extract_relation_frames(pred_txt)
    if not g_frames or not p_frames:
        return None
    caps_stems = frozenset(
        _canonical_stem(c)
        for c in (
            _extract_distinctive_caps(_canonicalize_claim_text(pred_txt))
            | _extract_distinctive_caps(_canonicalize_claim_text(gold_txt))
        )
    )

    for pv, pa, pb in p_frames:
        if pb == frozenset({("__clause__",)}):
            continue
        same_rel = [(ga, gb) for gv, ga, gb in g_frames if gv == pv and gb != frozenset({("__clause__",)})]
        if not same_rel:
            if pa != _UNSPEC_ENTITY and any(gv == pv for gv, _, _ in g_frames):
                return "unsupported_verb_recombination"
            continue
        # 1. Exact valid match exists -> no conflict for this frame
        if any(
            ((ga == _UNSPEC_ENTITY and pa == _UNSPEC_ENTITY) or _entities_match(pa, ga))
            and _entities_match(pb, gb, caps_stems)
            for ga, gb in same_rel
        ):
            continue
        # 2. Check subject/object role reversal: pred(A, B) matches gold(B, A)
        for ga, gb in same_rel:
            if ga != _UNSPEC_ENTITY and pa != _UNSPEC_ENTITY:
                if _entities_match(pa, gb) and _entities_match(pb, ga) and not _entities_match(pa, ga):
                    return "relational_role_reversal"
        # 3. Check actor invention on agentless passive: gold(__unspecified__, B) vs pred(Actor, B)
        for ga, gb in same_rel:
            if ga == _UNSPEC_ENTITY and pa != _UNSPEC_ENTITY and _entities_match(pb, gb, caps_stems):
                if not any(
                    gv2 == pv and ga2 != _UNSPEC_ENTITY and _entities_match(pa, ga2) and _entities_match(pb, gb2, caps_stems)
                    for gv2, ga2, gb2 in g_frames
                ):
                    return "unsupported_relational_actor"
        # 4. Check substituted/wrong actor on same object: gold(A, B) vs pred(C, B)
        for ga, gb in same_rel:
            if ga != _UNSPEC_ENTITY and pa != _UNSPEC_ENTITY and _entities_match(pb, gb, caps_stems) and not _entities_match(pa, ga):
                return "wrong_relational_actor"
        # 5. Check substituted/wrong object for same actor+verb: gold(A, B1) vs pred(A, B2)
        for ga, gb in same_rel:
            if ga != _UNSPEC_ENTITY and pa != _UNSPEC_ENTITY and _entities_match(pa, ga) and not _entities_match(pb, gb, caps_stems):
                return "wrong_relational_object"
    return None


_HEADING_LINE_RE = re.compile(r"^\s*#+\s*(.+?)\s*$")
_HEADING_ASSERTION_AUX_RE = re.compile(
    r"\b[A-Za-z0-9][\w-]*\s+(?:is|are|was|were|has|have|had|did|does|owns|belongs|remains|stayed|stays|awaits|lacks|may|might|must|cannot|will|"
    r"inspected|repaired|calibrated|upgraded|approved|rejected|proposed|cancelled|canceled|withdrew|retracted|"
    r"stored|moved|placed|replaced|installed|counted|sold|bought|packed|granted|borrowed|lent|sent|gave|found|said|claimed|confirmed|denied|caused|shipped|delivered)\b",
    re.I,
)


def _strip_non_assertive_headings(text: str) -> str:
    """Strip Markdown section headings (`# Title`) ONLY when they contain no verbal assertion."""
    out_lines: list[str] = []
    for raw_ln in (text or "").splitlines():
        m = _HEADING_LINE_RE.match(raw_ln)
        if not m:
            out_lines.append(raw_ln)
            continue
        hdr = m.group(1).strip()
        if _HEADING_ASSERTION_AUX_RE.search(hdr) or _extract_clause_frames(_canonicalize_claim_text(hdr)):
            out_lines.append(hdr if hdr.endswith((".", "!", "?")) else f"{hdr}.")
    return "\n".join(out_lines).strip()


_TABLE_HEADER_SYNONYMS: dict[str, str] = {
    "actor": "actor", "agent": "actor", "person": "actor", "who": "actor", "user": "actor", "worker": "actor",
    "technician": "actor", "engineer": "actor", "operator": "actor", "custodian": "actor", "owner": "actor",
    "reviewer": "actor", "approver": "actor", "inspector": "inspector", "auditor": "auditor",
    "sender": "sender", "giver": "sender", "lender": "sender", "issuer": "sender", "seller": "sender",
    "recipient": "recipient", "receiver": "recipient", "borrower": "recipient", "assignee": "recipient", "buyer": "recipient",
    "origin": "origin", "source": "origin", "from": "origin",
    "destination": "destination", "target": "destination", "to": "destination",
    "action": "action", "event": "action", "operation": "action", "activity": "action", "task": "action",
    "item": "item", "object": "item", "asset": "item", "equipment": "item", "device": "item", "subject": "item",
    "ledger": "item", "waiver": "item", "invoice": "item", "permit": "item", "unit": "item", "component": "item",
    "artifact": "item", "system": "item", "sensor": "item", "module": "item", "pump": "item", "valve": "item",
    "status": "status", "state": "status", "outcome": "status", "result": "status", "decision": "status",
    "date": "date", "when": "date", "day": "date",
    "location": "location", "where": "location", "place": "location", "room": "location", "site": "location",
}


def _canonical_table_header(raw_hdr: str, col_idx: int) -> str:
    low = " ".join(raw_hdr.strip().split()).casefold()
    if not low:
        return f"col{col_idx}"
    if low in _TABLE_HEADER_SYNONYMS:
        return _TABLE_HEADER_SYNONYMS[low]
    return _canonical_stem(low) or f"col{col_idx}"


def _table_rows_equal(pr: tuple[tuple[str, str], ...], gr: tuple[tuple[str, str], ...]) -> bool:
    """Compare two Markdown table rows with strict `(canonical_header, cell_value)` binding (never ignoring headers)."""
    return sorted(pr) == sorted(gr)


def _table_row_to_clause(row: tuple[tuple[str, str], ...]) -> str:
    """Convert a structured `(header, cell)` Markdown table row into an equivalent canonical prose sentence."""
    slot_map: dict[str, str] = {}
    extras: list[tuple[str, str]] = []
    for hdr, val in row:
        if not val or val in ("n/a", "-", "none"):
            continue
        if hdr in ("actor", "auditor", "audit", "inspector", "inspe", "techn", "engin", "opera", "custo", "own") and "actor" not in slot_map:
            slot_map["actor"] = val
            if hdr in ("auditor", "audit") and "action" not in slot_map:
                slot_map["default_action"] = "audited"
            elif hdr in ("inspector", "inspe") and "action" not in slot_map:
                slot_map["default_action"] = "inspected"
        elif hdr in ("sender", "recipient", "origin", "destination", "action", "status", "date", "location") and hdr not in slot_map:
            slot_map[hdr] = val
        elif hdr in ("item", "ledge", "waive", "invoi", "permi", "unit", "compo", "artif", "syste") and "item" not in slot_map:
            slot_map["item"] = val
        else:
            extras.append((hdr, val))

    actor = slot_map.get("actor", "")
    sender = slot_map.get("sender", "")
    recip = slot_map.get("recipient", "")
    orig = slot_map.get("origin", "")
    dest = slot_map.get("destination", "")
    action = slot_map.get("action") or slot_map.get("default_action", "")
    item = slot_map.get("item", "")
    status = slot_map.get("status", "")
    date_v = slot_map.get("date", "")
    loc_v = slot_map.get("location", "")

    core = ""
    if sender and recip and item:
        act_v = action or "sent"
        core = f"{sender} {act_v} {item} to {recip}"
    elif actor and action and item:
        core = f"{actor} {action} {item}"
    elif actor and status and item:
        if re.search(r"\b(?:withdrawn|retracted|revoked|cancelled|canceled)\b", status):
            core = f"{item} was {status} by {actor}"
        else:
            core = f"{actor} {status} {item}"
    elif item and status:
        core = f"{item} was {status}"
    elif actor and action:
        core = f"{actor} {action}"
    else:
        parts = [f"{h} {v}" for h, v in row if v]
        core = " ".join(parts)

    if orig and dest:
        core += f" from {orig} to {dest}"
    if loc_v:
        core += f" in {loc_v}"
    if date_v:
        core += f" on {date_v}"
    for eh, ev in extras:
        core += f" {eh} {ev}"
    return core.strip() + "."


def _strip_markdown_table_headers_only(text: str) -> str:
    """Remove Markdown table header rows (`| ColA | ColB |` immediately preceding `|---|---|`) while keeping data rows."""
    lines = (text or "").splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if (
            i + 1 < len(lines)
            and lines[i].strip().startswith("|")
            and lines[i].strip().endswith("|")
            and re.fullmatch(r"\|\s*[-:|\s]+\|", lines[i + 1].strip())
        ):
            i += 2
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _extract_markdown_table_rows(text: str) -> tuple[list[tuple[tuple[str, str], ...]], str]:
    """Extract ordered row-bound (canonical_col_header, canonical_cell_value) tuples from Markdown tables,
    plus the remaining non-table text."""
    lines = (text or "").splitlines()
    rows: list[tuple[tuple[str, str], ...]] = []
    non_table: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|") and s.endswith("|"):
            block: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                block.append(lines[i].strip())
                i += 1
            if len(block) >= 2 and re.fullmatch(r"\|\s*[-:|\s]+\|", block[1]):
                headers = [_canonical_table_header(c, ci) for ci, c in enumerate(block[0].strip("|").split("|"))]
                for rline in block[2:]:
                    if re.fullmatch(r"\|\s*[-:|\s]+\|", rline):
                        continue
                    cells = [_norm_unit(_canonicalize_claim_text(c.strip())) for c in rline.strip("|").split("|")]
                    padded_h = [headers[ci] if ci < len(headers) else f"col{ci}" for ci in range(len(cells))]
                    rows.append(tuple(zip(padded_h, cells)))
            else:
                for rline in block:
                    if not re.fullmatch(r"\|\s*[-:|\s]+\|", rline):
                        cells = [_norm_unit(_canonicalize_claim_text(c.strip())) for c in rline.strip("|").split("|")]
                        rows.append(tuple((f"col{ci}", c) for ci, c in enumerate(cells)))
        else:
            non_table.append(lines[i])
            i += 1
    return rows, "\n".join(non_table).strip()


_UNSUPPORTED_COMPLEX_GRAMMAR_RE = re.compile(
    r"\b(?:if|unless|whether|provided\s+that|assuming\s+that|would\s+have|could\s+have|should\s+have|might\s+have|"
    r"respectively|vice\s+versa|except\s+(?:when|if|for|that)|on\s+condition\s+that|as\s+long\s+as|so\s+long\s+as)\b",
    re.I,
)
_CONDITIONAL_MARKER_RE = re.compile(
    r"\b(?:if|unless|provided\s+that|assuming|would|permitted\s+only\s+when|on\s+condition\s+that|as\s+long\s+as|so\s+long\s+as)\b",
    re.I,
)
_HEDGED_EPISTEMIC_RE = re.compile(
    r"\b(?:probably|possibly|likely|unlikely|perhaps|maybe|apparently|allegedly|reportedly|ostensibly|"
    r"tentatively|suspected|presumed|rumored|unconfirmed|might\s+have|could\s+have|may\s+have|"
    r"might|could|may\s+be|appears?\s+to|appeared\s+to|seems?\s+to|seemed\s+to)\b",
    re.I,
)
_COMPOUND_COMPARATIVE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:no\s+more\s+than|not\s+more\s+than|at\s+most|up\s+to|less\s+than\s+or\s+equal\s+to|at\s+or\s+below|at\s+or\s+under|maximum\s+of)\s+(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "lte"),
    (re.compile(r"(?:<=|≤)\s*(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "lte"),
    (re.compile(r"\b(?:no\s+less\s+than|no\s+fewer\s+than|not\s+less\s+than|not\s+fewer\s+than|at\s+least|more\s+than\s+or\s+equal\s+to|greater\s+than\s+or\s+equal\s+to|at\s+or\s+above|at\s+or\s+over|minimum\s+of)\s+(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "gte"),
    (re.compile(r"(?:>=|≥)\s*(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "gte"),
    (re.compile(r"\b(?:strictly\s+below|strictly\s+under|strictly\s+less\s+than|less\s+than|fewer\s+than|lower\s+than|smaller\s+than|below|under|beneath)\s+(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "lt"),
    (re.compile(r"(?<![A-Za-z0-9-])<\s*(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "lt"),
    (re.compile(r"\b(?:strictly\s+above|strictly\s+over|strictly\s+more\s+than|strictly\s+greater\s+than|more\s+than|greater\s+than|higher\s+than|exceeding|exceeds|exceeded|above|over|beyond)\s+(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "gt"),
    (re.compile(r"(?<![A-Za-z0-9-])>\s*(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "gt"),
    (re.compile(r"\b(?:equal\s+to|equals|exactly)\s+(?P<t>-?\d+(?:\.\d+)?(?:\s+[a-z][a-z-]{1,18})?)", re.I), "eq"),
)
_COMPOUND_NO_SCRUB_RE = re.compile(
    r"\bno\s+(?:more\s+than|less\s+than|fewer\s+than|later\s+than|earlier\s+than|longer\s+pending)\b",
    re.I,
)
_NEGATION_CLAUSE_RE = re.compile(
    r"\b(?:did\s+not|does\s+not|do\s+not|was\s+not|were\s+not|is\s+not|are\s+not|has\s+not|have\s+not|had\s+not|"
    r"cannot|could\s+not|would\s+not|should\s+not|will\s+not|must\s+not|never|unable\s+to|incapable\s+of|"
    r"(?:failed|fails|neglected|omitted|forgot)\s+to|"
    r"not\s+(?:authorized|permitted|approved|applied|activated|verified|confirmed|established|measured|able\s+to|required\s+to|obligated\s+to)|"
    r"no\s+longer\s+(?!pending\b)|states\s+nothing|nothing\s+about|"
    r"no\s+(?!longer\s+pending\b|more\s+than\b|less\s+than\b|fewer\s+than\b|later\s+than\b|earlier\s+than\b)[a-z][a-z0-9_-]{2,}|"
    r"without\s+(?:any\s+)?[a-z][a-z0-9_-]{2,}|free\s+of\s+[a-z][a-z0-9_-]{2,}|absence\s+of\s+[a-z][a-z0-9_-]{2,}|"
    r"zero\s+[a-z][a-z0-9_-]{2,}|lack(?:s|ed|ing)?\s+[a-z][a-z0-9_-]{2,})\b",
    re.I,
)
_META_WITHDRAWN_RE = re.compile(
    r"^(?:the\s+)?(?:claim|report|statement|assertion|allegation|entry|record)\s+that\s+(?P<inner>.+?)\s+"
    r"(?:was|were|has\s+been|is)\s+(?:withdrawn|retracted|revoked|voided|refuted)\.?$",
    re.I,
)
_QUANTITY_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9:])(?P<num>-\d+(?:\.\d+)?|(?<!-)\d+(?:\.\d+)?)\s+(?!\d)(?P<unit>[a-z][a-z-]{1,18})"
    r"(?:(?:\s+per\s+|\s*/\s*)(?P<denom>[a-z][a-z-]{1,18}))?\b",
    re.I,
)
_CLOCK_TZ_PAT = (
    r"(?:UTC|GMT|Z|EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|"
    r"CET|CEST|BST|IST|JST|KST|AEST|AEDT|ACST|AWST|[+-]\d{2}:\d{2})"
)
_CLAUSE_CLOCK_TIME_RE = re.compile(
    r"(?:\bat\s+(?P<hm1>\d{1,2}:\d{2}(?::\d{2})?)(?:\s*(?P<ap1>a\.?m\.?|p\.?m\.?))?(?:\s*(?P<tz1>" + _CLOCK_TZ_PAT + r"))?(?![A-Za-z0-9])"
    r"|\b(?P<hm2>\d{1,2}:\d{2}(?::\d{2})?)(?:\s*(?P<ap2>a\.?m\.?|p\.?m\.?))?\s*(?P<tz2>" + _CLOCK_TZ_PAT + r")(?![A-Za-z0-9])"
    r"|\b(?P<hm3>\d{1,2}:\d{2}(?::\d{2})?)\s*(?P<ap3>a\.?m\.?|p\.?m\.?)(?![A-Za-z0-9])"
    r"|\b\d{4}-\d{2}-\d{2}[T\s](?P<hm4>\d{2}:\d{2}(?::\d{2})?)(?P<tz4>Z|[+-]\d{2}:\d{2}|\s*" + _CLOCK_TZ_PAT + r")?(?![A-Za-z0-9]))",
    re.I,
)
_LOCATIVE_PHRASE_RE = re.compile(
    r"\b(?:in|at|inside|within|into|stored\s+in|housed\s+in|located\s+in|storage\s+room\s+is)\s+"
    r"(?!\b(?:most|least|minimum|maximum|max|min|about|around|approximately|nearly|roughly|over|under|below|above)\b)"
    r"(?P<loc>(?:room|chamber|vault|bay|locker|station|zone|building|floor|hall|rack|unit|sector|hangar|dock|pier|ward|lab|wing|cell|aisle|silo|depot|berth|deck|suite|clinic)\s+[a-z0-9-]+|[A-Z][a-z]{2,15}\s+(?:\d+[A-Za-z0-9-]*|[A-Z]\d+)|\d{1,4})\b",
    re.I,
)
_NON_UNIT_WORDS = frozenset({
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "of", "in", "on", "at", "to", "from", "and", "or", "more", "less", "fewer",
})

_ANTONYM_OPPOSITION_GROUPS: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    (
        "integrity_state",
        frozenset({"intact", "undamaged", "unbroken", "sound", "whole", "serviceable", "functional", "operational"}),
        frozenset({"broken", "damaged", "cracked", "fractured", "ruptured", "shattered", "faulty", "defective", "inoperable", "inoperative", "nonfunctional", "non-functional", "nonoperational", "non-operational", "failed", "corroded", "severed", "leaking", "leaky", "destroyed"}),
    ),
    (
        "closure_state",
        frozenset({"open", "opened", "unlocked", "unsealed", "clear", "unblocked"}),
        frozenset({"closed", "shut", "locked", "sealed", "blocked", "obstructed", "clogged"}),
    ),
    (
        "online_state",
        frozenset({"online", "enabled", "connected", "engaged", "activated"}),
        frozenset({"offline", "disabled", "disconnected", "disengaged", "deactivated"}),
    ),
    (
        "safety_validity",
        frozenset({"safe", "stable", "normal", "nominal", "compliant", "valid"}),
        frozenset({"unsafe", "unstable", "abnormal", "hazardous", "noncompliant", "invalid", "expired"}),
    ),
    (
        "clean_dry_state",
        frozenset({"clean", "uncontaminated", "pure", "dry"}),
        frozenset({"dirty", "contaminated", "impure", "wet", "flooded"}),
    ),
    (
        "cardinal_vertical_flow",
        frozenset({"north", "northern", "upper", "inlet", "upstream", "inbound", "internal", "inner"}),
        frozenset({"south", "southern", "lower", "outlet", "downstream", "outbound", "external", "outer"}),
    ),
    (
        "cardinal_lateral",
        frozenset({"east", "eastern", "left", "port"}),
        frozenset({"west", "western", "right", "starboard"}),
    ),
    (
        "change_direction",
        frozenset({"increase", "increased", "increases", "increasing", "rise", "rose", "risen", "rises", "rising", "grow", "grew", "grown", "grows", "growing", "climb", "climbed", "climbs", "climbing", "expand", "expanded", "expands", "expanding", "accelerate", "accelerated", "accelerates"}),
        frozenset({"decrease", "decreased", "decreases", "decreasing", "drop", "dropped", "drops", "dropping", "fall", "fell", "fallen", "falls", "falling", "decline", "declined", "declines", "declining", "shrink", "shrank", "shrunk", "shrinks", "shrinking", "decelerate", "decelerated", "decelerates"}),
    ),
)

_BINARY_SPATIAL_SCRUB_RE = re.compile(
    r"\b(?:(?:to\s+the\s+|due\s+)?(?:left|right|north|south|east|west)\s+of|"
    r"in\s+front\s+of|in\s+back\s+of|ahead\s+of)\b",
    re.I,
)


def _check_antonym_conflict(text_a: str, text_b: str) -> str | None:
    sa = _BINARY_SPATIAL_SCRUB_RE.sub(" ", (text_a or "").casefold())
    sb = _BINARY_SPATIAL_SCRUB_RE.sub(" ", (text_b or "").casefold())
    wa = set(re.findall(r"[a-z]{3,}(?:-[a-z]+)?", sa))
    wb = set(re.findall(r"[a-z]{3,}(?:-[a-z]+)?", sb))
    for label, pos_s, neg_s in _ANTONYM_OPPOSITION_GROUPS:
        a_pos, a_neg = bool(wa & pos_s), bool(wa & neg_s)
        b_pos, b_neg = bool(wb & pos_s), bool(wb & neg_s)
        if (a_pos and not a_neg and b_neg and not b_pos) or (a_neg and not a_pos and b_pos and not b_neg):
            return f"contradictory_{label}"
    for x in wa - wb:
        for y in wb - wa:
            if len(x) >= 4 and len(y) >= 4:
                if x in ("un" + y, "non" + y, "non-" + y, "in" + y, "im" + y, "dis" + y) or y in (
                    "un" + x, "non" + x, "non-" + x, "in" + x, "im" + x, "dis" + x
                ):
                    return "morphological_antonym_conflict"
    return None


def _extract_clause_clock_times(cl_raw: str) -> frozenset[tuple[str, str]]:
    """Extract normalized `(HH:MM[:SS], TZ)` tuples from a single clause."""
    out: set[tuple[str, str]] = set()
    for m in _CLAUSE_CLOCK_TIME_RE.finditer(cl_raw or ""):
        hm = m.group("hm1") or m.group("hm2") or m.group("hm3") or m.group("hm4")
        if not hm:
            continue
        ap = (m.group("ap1") or m.group("ap2") or m.group("ap3") or "").replace(".", "").strip().casefold()
        tz = (m.group("tz1") or m.group("tz2") or m.group("tz4") or "").strip().upper()
        parts = hm.split(":")
        hh = int(parts[0])
        mm = int(parts[1])
        ss = int(parts[2]) if len(parts) > 2 else 0
        if ap == "am" and hh == 12:
            hh = 0
        elif ap == "pm" and hh < 12:
            hh += 12
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            continue
        if m.group("hm4") and len(parts) == 3 and (hh, mm, ss) in ((0, 0, 0), (23, 59, 59)):
            continue
        hm_norm = f"{hh:02d}:{mm:02d}:{ss:02d}" if ss else f"{hh:02d}:{mm:02d}"
        tz_norm = "UTC" if tz in ("Z", "+00:00", "-00:00", "UTC", "GMT") else tz
        out.add((hm_norm, tz_norm))
    return frozenset(out)


def _extract_comparators(cl_canon: str) -> frozenset[tuple[str, str]]:
    """Extract normalized `(operator, target_value_or_quantity)` pairs in longest-match-first order."""
    working = _norm_unit(cl_canon)
    found: set[tuple[str, str]] = set()
    for pat, op_tag in _COMPOUND_COMPARATIVE_RULES:
        def _repl(m: re.Match[str], tag: str = op_tag) -> str:
            tgt = " ".join(m.group("t").casefold().split())
            parts = tgt.split()
            if len(parts) == 2 and parts[1] not in _NON_UNIT_WORDS:
                tgt = f"{parts[0]} {_singularize_unit_stem(parts[1])}"
            elif len(parts) >= 1:
                tgt = parts[0]
            found.add((tag, tgt))
            return " " * len(m.group(0))

        working = pat.sub(_repl, working)
    return frozenset(found)


def _singularize_unit_stem(word: str) -> str:
    wl = word.casefold()
    if wl.endswith("ies") and len(wl) > 4:
        wl = wl[:-3] + "y"
    elif wl.endswith("es") and len(wl) > 4 and wl[-3] in "sxz":
        wl = wl[:-2]
    elif wl.endswith("s") and not wl.endswith("ss") and len(wl) > 3:
        wl = wl[:-1]
    return _canonical_stem(wl)


def _clause_epistemic_status(cl_canon: str) -> tuple[bool, str]:
    """Return (negated, epistemic_status) for a single atomic clause."""
    m_rep = _REPORTING_THAT_RE.match(cl_canon.strip())
    if m_rep:
        _, _, _, m_neg, m_vw = _parse_reporting_clause(m_rep)
        emb_neg, emb_st = _clause_epistemic_status(m_rep.group("emb"))
        if m_vw.startswith("den") and not m_neg:
            emb_neg = not emb_neg
        if m_vw.startswith(("claim", "alleg")):
            return emb_neg, "alleged"
        return emb_neg, emb_st

    low = _COMPOUND_NO_SCRUB_RE.sub(" ", cl_canon.casefold())
    m_meta = _META_WITHDRAWN_RE.match(cl_canon.strip())
    if m_meta:
        return False, "withdrawn"
    if any(k in low for k in ("not established", "cannot be established", "not been measured", "unmeasured", "unknown")):
        return True, "unestablished"
    if _CONDITIONAL_MARKER_RE.search(low) and "permitted;" not in low:
        return bool(_NEGATION_CLAUSE_RE.search(low)), "conditional"
    if _HEDGED_EPISTEMIC_RE.search(low):
        return bool(_NEGATION_CLAUSE_RE.search(low)), "hedged"
    if re.search(r"\b(?:withdrawn|retracted|revoked|voided)\b", low):
        return False, "withdrawn"
    if re.search(r"\b(?:cancelled|canceled|cancellation|aborted)\b", low):
        return False, "cancelled"
    if re.search(r"\b(?:rejected|refused|denied|declined|avoided|withheld|withholds|withhold|rejection|refusal|denial|blocked|prohibited|forbidden)\b", low):
        return False, "rejected"
    if _NEGATION_CLAUSE_RE.search(low):
        low_without_unapplied = re.sub(r"\b(?:has\s+not\s+been\s+applied|was\s+not\s+applied|not\s+applied|not\s+yet\s+applied)\b", " ", low)
        if not (
            re.search(r"\b(?:pending|waiting|await(?:s|ing))\b", low)
            and not _NEGATION_CLAUSE_RE.search(low_without_unapplied)
        ):
            return True, "negated"
    if re.search(r"\b(?:stopped|halted|ceased|quit|abandoned|discontinued|suspended|paused|interrupted)\s+[a-z]{3,}ing\b", low):
        return False, "terminated"
    if re.search(r"\b(?:postpon(?:ed|es|e|ing|ement)|defer(?:red|s|ring|ral)?|delay(?:ed|s|ing)?)\b", low):
        return False, "postponed"
    if (
        re.search(r"\b(?:propos(?:ed|es|al|ing)|pending|waiting|await(?:s|ing)|unapproved|draft)\b", low)
        and "no longer pending" not in cl_canon.casefold()
        and "no pending" not in low
        and not re.search(
            r"(?<!\bnot\s)\b(?:was|is|were|been)\s+(?:applied|completed|complete|activated|enacted|executed|finished)\b"
            r"|\b(?:applied|completed|enacted|executed)\s+(?:the\s+|an?\s+)?[^.,;]*\bproposal\b",
            low,
        )
    ):
        return False, "proposed"
    if re.search(r"\b(?:tried\s+to|tries\s+to|try\s+to|trying\s+to|attempted\s+to|attempts\s+to|attempt\s+to|attempting\s+to|sought\s+to|seeks\s+to|seek\s+to|endeavored\s+to)\b", low):
        return False, "attempt"
    if re.search(
        r"\b(?:must|should|ought\s+to|(?:has|have|had|need|needs|needed)\s+to|"
        r"(?:is|are|was|were)\s+(?:required|obligated|obliged|mandated|supposed|expected|instructed|ordered)\s+to)\b",
        low,
    ):
        return False, "obligation"
    if (
        _REL_PROGRESSIVE_TRANS_RE.search(cl_canon)
        or _PASSIVE_PROGRESSIVE_RE.search(low)
        or re.search(r"\b(?:started|began|commenced|resumed|continue[sd]?)\s+(?:to\s+[a-z]{3,}|[a-z]{3,}ing)\b", low)
    ):
        return False, "in_progress"
    if re.search(r"\b(?:can|able\s+to|capable\s+of)\b", low):
        return False, "capability"
    if re.search(r"\b(?:will|shall|(?:is|are|was|were)\s+(?:going|scheduled|slated|planned|due)\s+to|plans?\s+to|planned\s+to|intends?\s+to|intended\s+to)\b", low):
        return False, "future"
    if re.search(r"\b(?:usually|typically|normally|habitually|generally|routinely|ordinarily|customarily|tends?\s+to|tended\s+to)\b", low):
        return False, "habitual"
    if re.search(
        r"\b(?:approved|authorized|permitted)\s+(?:the\s+|an?\s+)?(?:" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+of\b",
        low,
    ) or re.search(
        r"\b(?:" + "|".join(_ACTION_NOUN_TO_VERB.keys()) + r")\s+of\s+[^.,;]+\s+" + _PASSIVE_AUX_PAT + r"\s+(?:approved|authorized|permitted)\b",
        low,
    ):
        return False, "approved_action"
    if re.search(r"\b(?:approved|approves|authorized|authorizes|permitted)\b", low):
        return False, "approved"
    return False, "occurred"


def _polarity_outcomes(s: str) -> tuple[bool, bool, bool, bool, bool]:
    refused = any(k in s for k in ("refused", "rejected", "denied", "withheld", "blocked", "prohibited", "forbidden"))
    cancelled = any(k in s for k in ("cancelled", "canceled", "cancellation", "aborted", "withdrawn", "retracted", "revoked", "voided"))
    pending = (
        any(k in s for k in ("pending", "waiting", "awaits", "awaiting", "proposed", "proposes"))
        and "no longer pending" not in s
        and "no pending" not in s
    )
    unestablished = any(k in s for k in ("not established", "unknown", "cannot be established", "not been measured", "unmeasured"))
    not_occurred = bool(_NEGATION_CLAUSE_RE.search(_COMPOUND_NO_SCRUB_RE.sub(" ", s))) or (
        not pending and any(k in s for k in ("not been applied", "has not begun", "was not applied"))
    )
    return (refused, cancelled, pending, unestablished, not_occurred)


def _extract_distinctive_caps(text: str) -> set[str]:
    discourse_connectors = {
        "however", "furthermore", "moreover", "otherwise", "therefore", "meanwhile", "nevertheless",
        "each", "both", "either", "neither", "several", "multiple", "other", "another", "such", "one",
        "before", "after", "if", "unless", "when", "while", "because", "although", "on", "in", "at",
        "until", "since", "through", "during", "earlier", "later", "all", "every", "only", "solely", "alone",
        "provided", "assuming", "except", "whenever", "wherever", "whether", "given", "despite", "regardless", "supposing",
        "for", "from", "with", "under", "without", "effective", "snapshot", "standing", "reference",
        "repair", "repairs", "inspection", "inspections", "calibration", "calibrations", "permit",
        "sensor", "beacon", "chamber", "room", "vault", "bay", "locker", "station",
        "what", "where", "why", "how", "which", "whom", "whose", "does", "did", "can", "will",
        "should", "would", "could", "give", "tell", "state", "find", "report", "answer",
        "summarize", "describe", "list", "explain", "cite", "preserve", "shorten", "rewrite",
        "actor", "action", "item", "sender", "recipient", "origin", "destination",
    }
    acronyms_ignore = {
        "utc", "gmt", "est", "edt", "cst", "cdt", "mst", "mdt", "pst", "pdt", "akst", "akdt", "hst",
        "cet", "cest", "bst", "ist", "jst", "kst", "aest", "aedt", "acst", "awst",
        "usd", "eur", "gbp", "jpy", "cad", "aud", "chf", "inr", "krw",
        "iso", "sha", "http", "https", "api", "sql", "cpu", "gpu", "ram", "ssd", "usb",
        "lan", "wan", "ssh", "tls", "tcp", "udp", "json", "yaml", "html", "uuid", "pdf", "csv",
    }
    no_tbl_hdrs = _strip_markdown_table_headers_only(text or "")
    scrubbed = re.sub(r"\b[A-Za-z]+-\d{1,6}\b", lambda m: " " * len(m.group(0)), no_tbl_hdrs)
    scrubbed = _LOCATIVE_PHRASE_RE.sub(lambda m: " " * len(m.group(0)), scrubbed)
    scrubbed = re.sub(r"\b(?:from|to)\s+(?:Room|Chamber|Vault|Bay|Locker|Station|Zone|Hangar|Building|Floor|Hall|Sector)\s+[A-Za-z0-9-]+\b", lambda m: " " * len(m.group(0)), scrubbed)
    out: set[str] = set()
    for m in re.finditer(r"\b(?:[A-Z][a-z]{2,}|[A-Z]{3,})\b", scrubbed):
        wl = m.group(0).casefold()
        if (
            wl in acronyms_ignore
            or wl in _COMMON_CAPITALIZED_WORDS
            or wl in _CLAIM_STOPWORDS
            or wl in _PARAPHRASE_STEM_MAP
            or wl in discourse_connectors
            or wl in _CARDINAL_ONES
            or wl in _CARDINAL_TENS
        ):
            continue
        start = m.start()
        prefix = scrubbed[:start].rstrip()
        is_sent_initial = (not prefix) or prefix[-1] in ".!?:\n#|-("
        if is_sent_initial and wl.endswith("ly"):
            continue
        out.add(wl)
    return out


_FINITE_CLAUSE_VERB_RE = re.compile(
    r"\b[A-Za-z0-9][\w.-]*\s+(?:[a-z]{3,}ed(?:\s+(?:out|in|up|down|on|off|over))?|"
    r"handles|handled|operates|operated|manages|managed|runs|ran|uses|used|holds|held|"
    r"keeps|kept|makes|made|takes|took|gives|gave|sends|sent|moves|moved|rolls|rolled|"
    r"serves|served|supports|supported|leads|led|tracks|tracked|monitors|monitored|controls|controlled)\b",
    re.I,
)


def _clause_has_verbal_predicate(cl_canon: str) -> bool:
    if _extract_clause_frames(cl_canon):
        return True
    if _HEADING_ASSERTION_AUX_RE.search(cl_canon):
        return True
    return bool(_FINITE_CLAUSE_VERB_RE.search(cl_canon))


def _event_order_signature(cl_canon: str, owners: dict[EntitySet, list[tuple[str, EntitySet]]]) -> tuple[Any, ...]:
    frames = _extract_clause_frames(cl_canon, owners)
    if frames:
        v, a, b = frames[0]
        return ("frame", v, tuple(sorted(a)), tuple(sorted(b)))
    stems = sorted(_content_stems(_norm_unit(cl_canon)) - _FRAMING_FILLER_STEMS)
    return ("stems", tuple(stems))


_COORD_VP_CONT_RE = re.compile(
    r"^(?P<left>.+?),?\s+\b(?:and|but)\s+(?P<adv>(?:on|in|at)\s+(?:\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}),?\s+)?"
    r"(?P<vp>(?:(?:did\s+not|does\s+not|do\s+not|never|was\s+not|were\s+not|is\s+not|was|were|is|will(?:\s+not)?|can|cannot|must(?:\s+not)?|should(?:\s+not)?|usually|typically|normally|tried\s+to|attempted\s+to|is\s+(?:going|scheduled|planned|able|required|obligated)\s+to)\s+)?"
    + _LEXICAL_TRANS_VERB_PAT
    + r"\s+.+)$",
    re.I,
)
_LEADING_SUBJECT_RE = re.compile(
    r"^(?:(?:On|In|At|During)\s+[^,]+,\s+)?(?P<subj>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,4})\s+"
    + _ACTIVE_AUX_PREFIX_PAT
    + _LEXICAL_TRANS_VERB_PAT,
    re.I,
)
_RESPECTIVELY_SENT_RE = re.compile(r"^(?P<body>.+?),?\s+\brespectively(?P<punct>[.!?])?$", re.I)
_RESPECTIVELY_CLAUSE_RE = re.compile(
    r"^(?P<lead>(?:(?:On|In|At|During)\s+[^,]+,\s+)?)"
    r"(?P<subjs>[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3}"
    r"(?:\s*,\s*[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})*"
    r"\s*,?\s+and\s+[A-Za-z0-9][\w'-]*(?:\s+[A-Za-z0-9][\w'-]*){0,3})\s+"
    r"(?P<vp>(?:" + _ACTIVE_AUX_PREFIX_PAT + _LEXICAL_TRANS_VERB_PAT + r"|"
    r"(?:are|were)\s+(?:stored|housed|located|placed|installed|kept|assigned)\s+(?:in|at|to)|"
    r"(?:are|were|have|had)(?:\s+[a-z][\w'-]*){0,2}))\s+"
    r"(?P<objs>.+)$",
    re.I,
)
_INANIMATE_NP_WORDS = frozenset({
    "stream", "service", "system", "systems", "team", "group", "committee", "board",
    "company", "vault", "bay", "room", "chamber", "sector", "station", "hangar",
    "pier", "dock", "vessel", "ship", "unit", "module", "sensor", "beacon", "valve",
    "pump", "archive", "report", "ledger", "proposal", "permit", "waiver", "invoice",
    "policy", "rule", "project", "portal", "gateway", "server", "cluster", "database",
    "bank", "table", "price", "pressure", "temperature", "defect", "rate", "range", "timeout",
})


def _expand_respectively_sentence(sent: str) -> list[str] | None:
    """Expand `<S1 and S2> <VP> <O1 and O2>, respectively` into positional atomic clauses when arity >= 2 matches."""
    m_rs = _RESPECTIVELY_SENT_RE.match(sent.strip())
    if not m_rs:
        return None
    m_rc = _RESPECTIVELY_CLAUSE_RE.match(m_rs.group("body").strip())
    if not m_rc:
        return None
    lead = m_rc.group("lead") or ""
    vp_raw = m_rc.group("vp").strip()
    objs_raw = m_rc.group("objs").strip()
    trail = ""
    m_tr = re.search(r"\s+(?P<tr_adj>(?:on|in|at)\s+\d{4}-\d{2}-\d{2})$", objs_raw, flags=re.I)
    if m_tr:
        trail = " " + m_tr.group("tr_adj")
        objs_raw = objs_raw[: m_tr.start()].strip()
    split_re = re.compile(r"\s*,\s*and\s+|\s*,\s*|\s+\band\b\s+", re.I)
    subjs = [x.strip() for x in split_re.split(m_rc.group("subjs").strip()) if x.strip()]
    objs = [x.strip() for x in split_re.split(objs_raw) if x.strip()]
    if len(subjs) < 2 or len(subjs) != len(objs):
        return None
    vp_sg = re.sub(
        r"^(?P<aux>are|were|have)\b",
        lambda m: {"are": "is", "were": "was", "have": "has"}[m.group("aux").casefold()],
        vp_raw,
        flags=re.I,
    )
    return [f"{lead}{s_i} {vp_sg} {o_i}{trail}." for s_i, o_i in zip(subjs, objs)]


def _clause_pronoun_gender(text: str) -> str:
    low = (text or "").casefold()
    has_fem = bool(re.search(r"\b(?:she|her|hers|herself)\b", low))
    has_masc = bool(re.search(r"\b(?:he|him|his|himself)\b", low))
    if has_fem and not has_masc:
        return "fem"
    if has_masc and not has_fem:
        return "masc"
    return ""


def _split_clauses_and_temporal_orders(
    text: str,
) -> tuple[list[tuple[str, str | None]], set[tuple[tuple[Any, ...], tuple[Any, ...]]]]:
    """Decompose text into `[(atomic_clause_canon, status_override)]` and directed `(earlier_sig, later_sig)` pairs."""
    cleaned = _strip_non_assertive_headings(text or "")
    canon = _canonicalize_claim_text(cleaned)
    owners = _extract_ownership_map(canon)

    raw_chunks: list[str] = []
    for line in canon.splitlines():
        ln = re.sub(r"^\s*(?:[-*•]|\d+\.)\s+", "", line.strip())
        if not ln:
            continue
        if ln.startswith("|") and ln.endswith("|"):
            continue
        for sent in re.split(r"(?<=[.!?])\s+", ln):
            st_sent = sent.strip()
            if not st_sent:
                continue
            semi_parts = [sp.strip() for sp in re.split(r";\s+", st_sent) if sp.strip()]
            if (
                len(semi_parts) > 1
                and all(_clause_has_verbal_predicate(sp) for sp in semi_parts)
                and all(
                    bool(_extract_distinctive_caps(sp))
                    or bool(re.search(r"\b[A-Za-z]+-\d{1,6}\b", sp))
                    or bool(re.match(r"^(?:the|this|that|these|those|he|she|they)\s+[a-z][\w'-]*\s+", sp, re.I))
                    for sp in semi_parts
                )
            ):
                raw_chunks.extend(semi_parts)
            else:
                raw_chunks.append(st_sent)

    clauses: list[tuple[str, str | None]] = []
    orders: set[tuple[tuple[Any, ...], tuple[Any, ...]]] = set()

    for sent in raw_chunks:
        expanded_resp = _expand_respectively_sentence(sent)
        if expanded_resp:
            for exp_cl in expanded_resp:
                clauses.append((exp_cl, None))
            continue

        m_meta = _META_WITHDRAWN_RE.match(sent)
        if m_meta:
            clauses.append((m_meta.group("inner").strip(), "withdrawn"))
            continue

        # Leading conditional: `If C1, C2` / `Unless C1, C2`
        m_cond = re.match(r"^(?:If|Unless|Provided\s+that|Assuming)\s+(?P<c1>[^,]+),\s*(?P<c2>.+)$", sent, flags=re.I)
        if m_cond and _clause_has_verbal_predicate(m_cond.group("c1")) and _clause_has_verbal_predicate(m_cond.group("c2")):
            clauses.append((m_cond.group("c1").strip(), "conditional"))
            clauses.append((m_cond.group("c2").strip(), "conditional"))
            continue

        # Temporal connectors: `Before C2, C1`, `After C1, C2`, `C1 before C2`, `C1 after C2`
        m_lead_before = re.match(r"^Before\s+(?P<c2>[^,]+),\s*(?P<c1>.+)$", sent, flags=re.I)
        if m_lead_before and _clause_has_verbal_predicate(m_lead_before.group("c1")) and _clause_has_verbal_predicate(m_lead_before.group("c2")):
            c1, c2 = m_lead_before.group("c1").strip(), m_lead_before.group("c2").strip()
            clauses.extend([(c1, None), (c2, None)])
            orders.add((_event_order_signature(c1, owners), _event_order_signature(c2, owners)))
            continue

        m_lead_after = re.match(r"^After\s+(?P<c1>[^,]+),\s*(?P<c2>.+)$", sent, flags=re.I)
        if m_lead_after and _clause_has_verbal_predicate(m_lead_after.group("c1")) and _clause_has_verbal_predicate(m_lead_after.group("c2")):
            c1, c2 = m_lead_after.group("c1").strip(), m_lead_after.group("c2").strip()
            clauses.extend([(c1, None), (c2, None)])
            orders.add((_event_order_signature(c1, owners), _event_order_signature(c2, owners)))
            continue

        m_mid_temp = re.match(r"^(?P<left>.+?)\s+(?P<conn>before|after)\s+(?P<right>.+)$", sent, flags=re.I)
        if m_mid_temp and _clause_has_verbal_predicate(m_mid_temp.group("left")) and _clause_has_verbal_predicate(m_mid_temp.group("right")):
            left_c, right_c = m_mid_temp.group("left").strip(), m_mid_temp.group("right").strip()
            conn = m_mid_temp.group("conn").casefold()
            clauses.extend([(left_c, None), (right_c, None)])
            if conn == "before":
                orders.add((_event_order_signature(left_c, owners), _event_order_signature(right_c, owners)))
            else:
                orders.add((_event_order_signature(right_c, owners), _event_order_signature(left_c, owners)))
            continue

        # Coordinating independent clauses: `C1, and C2` / `C1, while C2` where BOTH sides have subject + verbal predicate
        sub_parts = re.split(
            r",?\s+\b(?:and|but|while|whereas)\s+(?=(?:(?:on|in|at)\s+(?:\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}|[^,]+?)(?:,\s+|\s+))?(?:the\s+[a-z][\w'-]*\s+(?:of\s+[A-Za-z0-9][\w'-]*\s+)?|[A-Z][a-z0-9_'-]*\s))",
            sent,
        )
        if len(sub_parts) > 1 and all(_clause_has_verbal_predicate(sp) for sp in sub_parts):
            for sp in sub_parts:
                clauses.append((sp.strip(), None))
            continue

        # Coordinated verb phrase sharing subject: `<Subj> <VP1> and/but [on <Date>] <VP2>`
        m_cvp = _COORD_VP_CONT_RE.match(sent)
        if m_cvp and _clause_has_verbal_predicate(m_cvp.group("left")):
            vp_vw = m_cvp.group("v").casefold()
            m_subj = _LEADING_SUBJECT_RE.match(m_cvp.group("left").strip())
            if vp_vw not in _NON_LEXICAL_ED_WORDS and m_subj:
                subj_txt = m_subj.group("subj").strip()
                if not re.search(r"\b(?:is|was|were|been|not|never)\b$", subj_txt, re.I):
                    c1 = m_cvp.group("left").strip()
                    adv_txt = (m_cvp.group("adv") or "").strip()
                    vp_txt = m_cvp.group("vp").strip()
                    # Resolve standalone object pronoun `it` in VP2 against VP1's explicit direct object NP
                    m_c1_tr = _REL_ACTIVE_TRANS_RE.search(c1)
                    if m_c1_tr:
                        c1_obj = m_c1_tr.group("b").strip()
                        if c1_obj and c1_obj.casefold() not in ("it", "them", "him", "her"):
                            vp_txt = re.sub(
                                r"\bit\b(?=\s*(?:[.,;!?]|$|\b(?:in|at|on|to|from|with|for|before|after)\b))",
                                c1_obj,
                                vp_txt,
                                count=1,
                                flags=re.I,
                            )
                    c2 = f"{adv_txt} {subj_txt} {vp_txt}".strip() if adv_txt else f"{subj_txt} {vp_txt}"
                    if _clause_has_verbal_predicate(c2):
                        clauses.extend([(c1, None), (c2, None)])
                        continue

        clauses.append((sent, None))

    # Discourse coreference pass: resolve clause-initial `She`/`He` when prior clauses introduce a unique human proper-name actor,
    # and standalone object pronoun `it` when prior clauses introduce a unique direct-object NP,
    # while preserving grammatical gender (`__pron_fem__` / `__pron_masc__`) so `She` vs `He` contradictions are always caught.
    resolved_clauses: list[tuple[str, str | None]] = []
    prior_human_map: dict[str, str] = {}
    prior_object_map: dict[str, str] = {}
    for cl_txt, st_ov in clauses:
        cur_txt = cl_txt.strip()
        cur_st = st_ov
        m_anaph = re.match(
            r"^(?P<lead>(?:(?:Later|Subsequently|Afterwards|Then|On\s+[^,]+),\s+)?)"
            r"(?P<pron>She|He)\b(?P<rest>\s+.+)$",
            cur_txt,
        )
        if m_anaph and len(prior_human_map) == 1:
            pron_w = m_anaph.group("pron").casefold()
            ptag = "__pron_fem__" if pron_w == "she" else "__pron_masc__"
            ant_np = next(iter(prior_human_map.values()))
            cur_txt = f"{m_anaph.group('lead')}{ant_np}{m_anaph.group('rest')}"
            cur_st = f"{cur_st}|{ptag}" if cur_st else ptag
        if len(prior_object_map) == 1 and re.search(
            r"\s+\bit\b(?=\s*(?:[.,;!?]|$|\b(?:in|at|on|to|from|with|for|before|after)\b))",
            cur_txt,
            flags=re.I,
        ):
            obj_ant = next(iter(prior_object_map.values()))
            cur_txt = re.sub(
                r"(\s+)\bit\b(?=\s*(?:[.,;!?]|$|\b(?:in|at|on|to|from|with|for|before|after)\b))",
                lambda m_it, rep=obj_ant: f"{m_it.group(1)}{rep}",
                cur_txt,
                count=1,
                flags=re.I,
            )
        resolved_clauses.append((cur_txt, cur_st))

        # Collect candidate direct-object NPs from this clause for subsequent clauses
        m_tr_obj = _REL_ACTIVE_TRANS_RE.search(cl_txt)
        if m_tr_obj:
            raw_obj = m_tr_obj.group("b").strip()
            obj_low = " ".join(raw_obj.casefold().split())
            if raw_obj and obj_low not in ("it", "them", "him", "her", "this", "that") and obj_low not in prior_human_map:
                prior_object_map.setdefault(obj_low, raw_obj)

        # Collect candidate human proper-name NPs from this clause for subsequent clauses
        for m_np in re.finditer(r"(?<![A-Za-z0-9-])([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})?)(?![A-Za-z0-9-]|\s+\d)", cl_txt):
            cand_np = m_np.group(1).strip()
            parts_low = [w.casefold() for w in cand_np.split()]
            if any(
                w in _COMMON_CAPITALIZED_WORDS
                or w in _CLAIM_STOPWORDS
                or w in _PARAPHRASE_STEM_MAP
                or w in _INANIMATE_NP_WORDS
                or w in _CARDINAL_ONES
                or w in _CARDINAL_TENS
                or w in ("she", "her", "he", "him", "his", "they", "them", "later", "before", "after", "if", "unless", "when", "while")
                for w in parts_low
            ):
                continue
            key_low = " ".join(parts_low)
            prior_human_map.setdefault(key_low, cand_np)

    return resolved_clauses, orders


_EXCLUSIVE_FOCUS_RE = re.compile(
    r"\b(?:only|sole)\s+(?!if\b|when\b|after\b|before\b|because\b|where\b|while\b|once\b|twice\b|thrice\b|that\b|"
    r"\d+\s+(?:time|times|hour|hours|day|days|minute|minutes|second|seconds)\b)"
    r"(?P<np>[A-Za-z0-9][\w'-]*(?:\s+(?!\b(?:is|are|was|were|has|have|had|did|does|do|can|could|will|would|shall|may|might|must|remains|[a-z]{3,}ed|[a-z]{3,}s)\b)[A-Za-z0-9][\w'-]*){0,2})",
    re.I,
)
_MONTH_DAY_NO_YEAR_RE = re.compile(
    r"\b(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(?P<day>\d{1,2})\b",
    re.I,
)
_TEMPORAL_BOUND_RE = re.compile(
    r"\b(?P<op>up\s+until|until|through|since|starting\s+on)\s+"
    r"(?P<dt>\d{4}-\d{2}-\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2})\b",
    re.I,
)


def _extract_exclusive_focus(cl_canon: str) -> frozenset[EntitySet]:
    out: set[EntitySet] = set()
    for m in _EXCLUSIVE_FOCUS_RE.finditer(cl_canon):
        es = _entity_role_tokens(m.group("np"))
        if es:
            out.add(es)
    return frozenset(out)


def _exclusive_focus_matches(pa: frozenset[EntitySet], ga: frozenset[EntitySet]) -> bool:
    if not pa and not ga:
        return True
    if len(pa) != len(ga):
        return False
    rem = list(ga)
    for pe in pa:
        idx = next((i for i, ge in enumerate(rem) if _entities_match(pe, ge)), -1)
        if idx < 0:
            return False
        rem.pop(idx)
    return True


def _extract_clause_proposition(
    cl_canon: str,
    status_override: str | None,
    owners: dict[EntitySet, list[tuple[str, EntitySet]]],
) -> dict[str, Any]:
    """Build a structured slot-bound proposition representation for one atomic clause."""
    pronoun_gender = _clause_pronoun_gender(cl_canon)
    eff_override = status_override
    if eff_override:
        if eff_override in ("__pron_fem__", "__pron_masc__"):
            pronoun_gender = "fem" if eff_override == "__pron_fem__" else "masc"
            eff_override = None
        elif "|__pron_" in eff_override:
            base_st, ptag = eff_override.split("|", 1)
            pronoun_gender = "fem" if ptag == "__pron_fem__" else "masc"
            eff_override = base_st or None

    norm = _norm_unit(cl_canon)
    negated, status = _clause_epistemic_status(cl_canon)
    if eff_override is not None:
        status = eff_override
        if status == "withdrawn":
            negated = False

    matrix_info: tuple[str, EntitySet, EntitySet, bool] | None = None
    m_rep = _REPORTING_THAT_RE.match(cl_canon.strip())
    if m_rep:
        m_pred, m_act, m_recip, m_neg, _ = _parse_reporting_clause(m_rep)
        matrix_info = (m_pred, m_act, m_recip, m_neg)

    comparators = _extract_comparators(cl_canon)
    entity_comparatives = _extract_entity_comparatives(cl_canon)
    exclusive_focus = _extract_exclusive_focus(cl_canon)
    _, purpose_preds, purpose_stems = _split_purpose_adjunct(cl_canon)
    transfers, origins, destinations = _extract_clause_transfer_and_endpoints(cl_canon)
    clock_times = _extract_clause_clock_times(cl_canon)

    t_bounds: set[tuple[str, str]] = set()
    for tm in _TEMPORAL_BOUND_RE.finditer(norm):
        op_w = tm.group("op").casefold()
        op_canon = "until" if ("until" in op_w or op_w == "through") else "since"
        t_bounds.add((op_canon, " ".join(tm.group("dt").casefold().split())))

    temporal_phase = ""
    if re.search(r"\b(?:previously|formerly|earlier|originally|initially)\b", norm):
        temporal_phase = "past_prior"
    elif re.search(r"\b(?:currently|presently|at\s+present|now)\b", norm):
        temporal_phase = "present_current"

    iso_dates = frozenset(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", norm))
    without_dates = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", norm)
    md_dates: set[str] = set()
    for mm in _MONTH_DAY_NO_YEAR_RE.finditer(without_dates):
        mn = _MONTH_TO_NUM.get(mm.group("mon").rstrip(".").casefold(), 0)
        dy = int(mm.group("day"))
        if 1 <= mn <= 12 and 1 <= dy <= 31:
            md_dates.add(f"{mn:02d}-{dy:02d}")
    without_dates = _MONTH_DAY_NO_YEAR_RE.sub(" ", without_dates)

    hyphen_ids = frozenset(re.findall(r"\b[a-z]+-\d{1,6}\b", without_dates))
    without_ids = re.sub(r"\b(?:[a-z]+-\d{1,6}|v\d+(?:\.\d+)+)\b", " ", without_dates)
    without_endpoints = _FROM_TO_ENDPOINT_RE.sub(" ", without_ids)

    locs = frozenset(" ".join(m.group("loc").casefold().split()) for m in _LOCATIVE_PHRASE_RE.finditer(without_endpoints))
    without_locs = _LOCATIVE_PHRASE_RE.sub(" ", without_endpoints)

    quantities: set[tuple[str, str]] = set()
    for qm in _QUANTITY_UNIT_RE.finditer(without_locs):
        u_raw = qm.group("unit").casefold()
        if u_raw not in _NON_UNIT_WORDS:
            u_norm = _singularize_unit_stem(u_raw)
            denom_raw = (qm.group("denom") or "").casefold()
            if denom_raw and denom_raw not in _NON_UNIT_WORDS:
                denom_norm = _singularize_unit_stem(_CONVERTIBLE_UNITS[denom_raw][0] if denom_raw in _CONVERTIBLE_UNITS and _CONVERTIBLE_UNITS[denom_raw][1] == 1.0 else denom_raw)
                u_norm = f"{u_norm}_per_{denom_norm}"
            quantities.add((qm.group("num"), u_norm))

    bare_nums = frozenset(
        m.group("num")
        for m in re.finditer(r"(?<![A-Za-z0-9:])(?P<num>-\d+(?:\.\d+)?|(?<!-)\d+(?:\.\d+)?)\b", without_ids)
    )
    caps = frozenset(_extract_distinctive_caps(cl_canon))
    frames = _extract_clause_frames(cl_canon, owners)
    resolved_frame_ids = frozenset(
        t for _, fa, fb in frames for tup in (fa | fb) for t in tup if re.fullmatch(r"[a-z]+-\d{1,6}", t)
    )
    hyphen_ids = hyphen_ids | resolved_frame_ids
    predicates = frozenset(gv for gv, _, gb in frames if gb != frozenset({("__clause__",)}))
    pronoun_filler = {"his", "her", "their", "its"} if resolved_frame_ids else set()
    core_stems = frozenset(((_content_stems(norm) - _FRAMING_FILLER_STEMS) - pronoun_filler) | resolved_frame_ids)
    return {
        "raw": cl_canon,
        "norm": norm,
        "negated": negated,
        "status": status,
        "pronoun_gender": pronoun_gender,
        "matrix_info": matrix_info,
        "comparators": comparators,
        "entity_comparatives": entity_comparatives,
        "exclusive_focus": exclusive_focus,
        "temporal_bounds": frozenset(t_bounds),
        "temporal_phase": temporal_phase,
        "purpose_preds": purpose_preds,
        "purpose_stems": purpose_stems,
        "transfers": tuple(transfers),
        "origins": origins,
        "destinations": destinations,
        "clock_times": clock_times,
        "iso_dates": iso_dates,
        "month_day_dates": frozenset(md_dates),
        "hyphen_ids": hyphen_ids,
        "caps": caps,
        "locations": locs,
        "quantities": frozenset(quantities),
        "bare_nums": bare_nums,
        "frames": frames,
        "predicates": predicates,
        "core_stems": core_stems,
    }


_VOICE_PARAPHRASE_LIGHT_STEMS = frozenset({
    "was", "were", "been", "by", "never", "not", "did", "does", "role", "roles",
    "comple", "underw", "receiv", "below", "under", "above", "over", "less", "more", "most", "least", "than",
    "proba", "likel", "possi", "perha", "maybe",
})
_TRANSFER_SURFACE_VERB_STEMS = frozenset({
    "give", "send", "deliv", "ship", "move", "issue", "grant", "receiv", "lend", "borrow", "sell", "buy",
})
_COMP_SURFACE_ADJ_STEMS = frozenset({
    "heavi", "light", "larger", "bigger", "small", "higher", "greate", "lower", "lesser",
    "faster", "quick", "slower", "longer", "short", "wider", "broad", "narrow",
    "deeper", "shallo", "thick", "thinn", "hotter", "warmer", "colder", "cooler",
    "strong", "weaker", "older", "elder", "newer", "young", "earli", "sooner", "later",
    "louder", "quiet", "bright", "dimmer", "more", "less", "fewer",
    "left", "right", "north", "south", "east", "west", "above", "atop", "below",
    "benea", "under", "front", "ahead", "behin", "back", "locat", "posit", "situa",
    "mount", "lie", "lies", "lay", "sit", "sits", "sat", "stand", "stood", "due",
})


def _matrix_info_matches(
    pm: tuple[str, EntitySet, EntitySet, bool] | None,
    gm: tuple[str, EntitySet, EntitySet, bool] | None,
) -> bool:
    if pm is None and gm is None:
        return True
    if pm is None or gm is None:
        return False
    pred_ok = pm[0] == gm[0] or (bool(pm[2]) and bool(gm[2]) and {pm[0], gm[0]} <= {"say", "tell"})
    recip_ok = (not pm[2] and not gm[2]) or (bool(pm[2]) and bool(gm[2]) and _entities_match(pm[2], gm[2]))
    return pred_ok and pm[3] == gm[3] and _entities_match(pm[1], gm[1]) and recip_ok


def _transfers_match(
    pt: tuple[tuple[str, EntitySet, EntitySet, EntitySet], ...],
    gt: tuple[tuple[str, EntitySet, EntitySet, EntitySet], ...],
) -> bool:
    if not pt and not gt:
        return True
    if len(pt) != len(gt):
        return False
    rem = list(gt)
    for pk, ps, pd, pth in pt:
        idx = next(
            (
                i for i, (gk, gs, gd, gth) in enumerate(rem)
                if pk == gk and _entities_match(ps, gs) and _entities_match(pd, gd) and _entities_match(pth, gth)
            ),
            -1,
        )
        if idx < 0:
            return False
        rem.pop(idx)
    return True


def _proposition_entailed_by(
    p: dict[str, Any],
    g: dict[str, Any],
    *,
    shared_single_topic_id: str | None = None,
) -> bool:
    """True iff every bound event slot in `p` is jointly entailed by the single witness proposition `g`."""
    if p["negated"] != g["negated"]:
        return False
    if p["status"] != g["status"]:
        return False
    if p["pronoun_gender"] and g["pronoun_gender"] and p["pronoun_gender"] != g["pronoun_gender"]:
        return False
    if not _matrix_info_matches(p["matrix_info"], g["matrix_info"]):
        return False
    if p["comparators"] != g["comparators"]:
        return False
    if not _entity_comparatives_match(p["entity_comparatives"], g["entity_comparatives"]):
        return False
    if not _exclusive_focus_matches(p["exclusive_focus"], g["exclusive_focus"]):
        return False
    if p["temporal_bounds"] != g["temporal_bounds"]:
        return False
    if (p["temporal_phase"] == "past_prior") != (g["temporal_phase"] == "past_prior"):
        return False
    if p["temporal_phase"] and g["temporal_phase"] and p["temporal_phase"] != g["temporal_phase"]:
        return False
    if p["purpose_preds"] != g["purpose_preds"]:
        return False
    if (p["origins"] or g["origins"]) and not _entities_match(p["origins"], g["origins"]):
        return False
    if (p["destinations"] or g["destinations"]) and not _entities_match(p["destinations"], g["destinations"]):
        return False
    if not _transfers_match(p["transfers"], g["transfers"]):
        return False
    if p["clock_times"] != g["clock_times"]:
        return False
    if _check_antonym_conflict(p["raw"], g["raw"]) is not None:
        return False
    if p["norm"] == g["norm"]:
        return True
    if p["iso_dates"] != g["iso_dates"]:
        return False
    if p["month_day_dates"] != g["month_day_dates"]:
        return False
    if p["quantities"] != g["quantities"]:
        return False
    if p["bare_nums"] != g["bare_nums"]:
        return False
    if (p["locations"] or g["locations"]) and p["locations"] != g["locations"]:
        return False
    p_non_cl_frames = [(v, a, b) for v, a, b in p["frames"] if b != frozenset({("__clause__",)})]
    g_non_cl_frames = [(v, a, b) for v, a, b in g["frames"] if b != frozenset({("__clause__",)})]
    nominalized_cause_subevent = (
        not g_non_cl_frames
        and not g["negated"]
        and g["status"] == "occurred"
        and bool(g["core_stems"])
        and g["caps"] <= p["caps"]
        and g["hyphen_ids"] <= p["hyphen_ids"]
        and any(
            pv == "cause" and g["core_stems"] <= _entities_flat_tokens(pa)
            for pv, pa, _ in p_non_cl_frames
        )
    )
    if nominalized_cause_subevent:
        return True

    if p["caps"] != g["caps"]:
        return False
    if p["hyphen_ids"] != g["hyphen_ids"]:
        if not (
            shared_single_topic_id
            and p["hyphen_ids"] <= g["hyphen_ids"]
            and (g["hyphen_ids"] - p["hyphen_ids"]) == {shared_single_topic_id}
        ):
            return False

    caps_stems = frozenset(_canonical_stem(c) for c in (p["caps"] | g["caps"]))
    if p_non_cl_frames or g_non_cl_frames:
        if p["predicates"] != g["predicates"]:
            return False
        for pv, pa, pb in p_non_cl_frames:
            if not any(
                gv == pv
                and ((ga == _UNSPEC_ENTITY and pa == _UNSPEC_ENTITY) or _entities_match(pa, ga))
                and _entities_match(pb, gb, caps_stems)
                for gv, ga, gb in g_non_cl_frames
            ):
                return False

    g_core = g["core_stems"]
    p_core = p["core_stems"]
    if not g_core:
        return p["norm"] == g["norm"]

    extra_light = set(_VOICE_PARAPHRASE_LIGHT_STEMS)
    if p["transfers"] and g["transfers"]:
        extra_light |= _TRANSFER_SURFACE_VERB_STEMS
    if "cause" in (p["predicates"] & g["predicates"]):
        extra_light |= {"cause", "resul", "lead", "led", "stem", "deriv", "contr"}
    if "depen" in (p["predicates"] & g["predicates"]):
        extra_light |= {"depen", "reli", "rely", "hing", "rest"}
    if p["entity_comparatives"] and g["entity_comparatives"]:
        extra_light |= _COMP_SURFACE_ADJ_STEMS | {"weigh", "cost", "measu", "last", "take", "hold", "carri", "produ", "consu"}
    if p["exclusive_focus"] and g["exclusive_focus"]:
        extra_light |= {"only", "sole", "solel", "alone"}
    if p["status"] == g["status"] == "capability":
        extra_light |= {"can", "able", "capab", "unabl", "canno"}
    elif p["status"] == g["status"] == "obligation":
        extra_light |= {"must", "shoul", "ought", "requi", "oblig", "manda", "suppo", "expec", "instr", "order", "need", "needs", "neede"}
    elif p["status"] == g["status"] == "in_progress":
        extra_light |= {"being", "curre", "prese", "activ", "still", "now", "start", "began", "comme", "resum"}
    elif p["status"] == g["status"] == "terminated":
        extra_light |= {"halt", "cease", "quit", "aband", "disco", "suspe", "pause", "inter"}
    elif p["status"] == g["status"] == "future":
        extra_light |= {"will", "shall", "going", "sched", "slate", "plan", "plans", "plann", "inten", "due", "expec"}
    elif p["status"] == g["status"] == "habitual":
        extra_light |= {"usual", "typic", "norma", "habit", "gener", "routi", "ordin", "custo", "tend", "tends"}
    elif p["status"] == g["status"] == "attempt":
        extra_light |= {"tried", "tries", "try", "tryin", "attem", "sough", "endea"}
    if p["temporal_phase"] and p["temporal_phase"] == g["temporal_phase"]:
        extra_light |= {"previ", "forme", "earli", "origi", "initi", "curre", "prese", "now", "activ"}
    if p["temporal_bounds"] and p["temporal_bounds"] == g["temporal_bounds"]:
        extra_light |= {"until", "throu", "since", "start", "up"}
    if p["purpose_preds"] and p["purpose_preds"] == g["purpose_preds"]:
        extra_light |= {"order", "so"}

    # Reject 1-for-1 unmapped content-word substitutions (e.g. `intact` -> `broken`, `pipe` -> `hose`, `cooling` -> `heating`)
    p_unexplained = (p_core - g_core) - extra_light
    g_unexplained = (g_core - p_core) - extra_light
    if shared_single_topic_id:
        g_unexplained = g_unexplained - {shared_single_topic_id}
    if p_unexplained and g_unexplained:
        return False

    g_subst = (g_core - extra_light) or g_core
    p_subst = (p_core - extra_light) or p_core
    rec = len(g_subst & p_core) / max(1, len(g_subst))
    prec = len(p_subst & g_core) / max(1, len(p_subst))
    return rec >= 0.72 and prec >= 0.70


def _has_unexpanded_complex_grammar(clauses_raw: list[tuple[str, str | None]]) -> bool:
    for cl_txt, st_ov in clauses_raw:
        if st_ov and (st_ov == "conditional" or st_ov.startswith("conditional|")):
            return True
        if _UNSUPPORTED_COMPLEX_GRAMMAR_RE.search(cl_txt):
            return True
    return False


def _evaluate_multiclause_fidelity(
    pred_txt: str,
    gold_txt: str,
    *,
    support_txt: str = "",
) -> dict[str, Any]:
    """Event-bound, row-bound, and order-sensitive equivalence across single- or multi-clause passages."""
    p_stripped = _strip_non_assertive_headings(pred_txt or "")
    g_stripped = _strip_non_assertive_headings(gold_txt or "")
    pn = _norm_unit(_canonicalize_claim_text(p_stripped))
    gn = _norm_unit(_canonicalize_claim_text(g_stripped))
    if pn == gn:
        return {"ok": True, "critical": False, "uncertain": False, "reason": "exact", "recall": 1.0, "precision": 1.0}
    if not pn or not gn:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "empty_or_missing_claim", "recall": 0.0, "precision": 0.0}

    # 1. Date-only vs borrowed clock-time check (run on uncanonicalized strings to preserve clocks)
    if retain_guard.date_only_clock_violations(p_stripped, [g_stripped]):
        return {"ok": False, "critical": True, "uncertain": False, "reason": "unsupported_clock_time", "recall": 0.0, "precision": 0.0}

    # 2. Markdown table row-binding, header-swap, & bidirectional table <-> prose conversion
    p_rows, p_prose = _extract_markdown_table_rows(p_stripped)
    g_rows, g_prose = _extract_markdown_table_rows(g_stripped)
    if g_rows and p_rows:
        if len(p_rows) != len(g_rows):
            return {
                "ok": False,
                "critical": True,
                "uncertain": False,
                "reason": f"table_row_count_mismatch:{len(p_rows)}_vs_{len(g_rows)}",
                "recall": 0.0,
                "precision": 0.0,
            }
        remaining_g = list(g_rows)
        for pr in p_rows:
            match_idx = next(
                (idx for idx, gr in enumerate(remaining_g) if _table_rows_equal(pr, gr)),
                -1,
            )
            if match_idx < 0:
                return {
                    "ok": False,
                    "critical": True,
                    "uncertain": False,
                    "reason": "table_row_binding_mismatch",
                    "recall": 0.0,
                    "precision": 0.0,
                }
            remaining_g.pop(match_idx)
        if not p_prose and not g_prose:
            return {"ok": True, "critical": False, "uncertain": False, "reason": "table_rows_equiv", "recall": 1.0, "precision": 1.0}

    p_eff_text = p_prose if (g_rows and p_rows) else ("\n".join([_table_row_to_clause(r) for r in p_rows] + ([p_prose] if p_prose else [])) if p_rows else p_stripped)
    g_eff_text = g_prose if (g_rows and p_rows) else ("\n".join([_table_row_to_clause(r) for r in g_rows] + ([g_prose] if g_prose else [])) if g_rows else g_stripped)
    pn = _norm_unit(_canonicalize_claim_text(p_eff_text))
    gn = _norm_unit(_canonicalize_claim_text(g_eff_text))

    # 3. Decompose clauses & temporal precedence constraints (`before` / `after`)
    p_clauses_raw, p_orders = _split_clauses_and_temporal_orders(p_eff_text)
    g_clauses_raw, g_orders = _split_clauses_and_temporal_orders(g_eff_text)

    for earlier, later in p_orders:
        if (later, earlier) in g_orders:
            return {"ok": False, "critical": True, "uncertain": False, "reason": "temporal_order_inversion", "recall": 0.0, "precision": 0.0}
    if g_orders != p_orders:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "temporal_order_mismatch", "recall": 0.0, "precision": 0.0}

    p_owners = _extract_ownership_map(p_eff_text)
    g_owners = _extract_ownership_map(g_eff_text)
    p_props = [_extract_clause_proposition(c, st, p_owners) for c, st in p_clauses_raw]
    g_props = [_extract_clause_proposition(c, st, g_owners) for c, st in g_clauses_raw]

    # 4. Conditional / hedged / modal / aspectual epistemic guard & unsupported complex grammar
    g_has_cond = any(gp["status"] == "conditional" for gp in g_props)
    p_has_cond = any(pp["status"] == "conditional" for pp in p_props)
    if g_has_cond and not p_has_cond:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "conditional_upgraded_to_factual", "recall": 0.0, "precision": 0.0}
    g_has_hedged = any(gp["status"] == "hedged" for gp in g_props)
    p_has_hedged = any(pp["status"] in ("hedged", "conditional") for pp in p_props)
    if g_has_hedged and not p_has_hedged:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "hedged_claim_upgraded_to_factual", "recall": 0.0, "precision": 0.0}
    for non_occ_st in ("capability", "obligation", "in_progress", "terminated", "future", "habitual", "attempt", "postponed"):
        if any(gp["status"] == non_occ_st for gp in g_props) and not any(pp["status"] == non_occ_st for pp in p_props):
            return {
                "ok": False,
                "critical": True,
                "uncertain": False,
                "reason": f"modality_or_aspect_upgraded_to_factual:{non_occ_st}",
                "recall": 0.0,
                "precision": 0.0,
            }
    # 5. Global directional relation check + comparators + clock times + antonyms + numbers/IDs + proper nouns
    rel_conf = _check_relation_frame_conflicts(p_eff_text, g_eff_text)
    if rel_conf is not None:
        return {"ok": False, "critical": True, "uncertain": False, "reason": rel_conf, "recall": 0.0, "precision": 0.0}

    g_comps = set().union(*(gp["comparators"] for gp in g_props)) if g_props else set()
    p_comps = set().union(*(pp["comparators"] for pp in p_props)) if p_props else set()
    if g_comps != p_comps:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "comparator_direction_mismatch", "recall": 0.0, "precision": 0.0}

    g_clocks = set().union(*(gp["clock_times"] for gp in g_props)) if g_props else set()
    p_clocks = set().union(*(pp["clock_times"] for pp in p_props)) if p_props else set()
    if g_clocks != p_clocks:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "clock_time_or_timezone_mismatch", "recall": 0.0, "precision": 0.0}

    ant_conf = _check_antonym_conflict(p_eff_text, g_eff_text)
    if ant_conf is not None and len(p_props) <= 1 and len(g_props) <= 1:
        return {"ok": False, "critical": True, "uncertain": False, "reason": ant_conf, "recall": 0.0, "precision": 0.0}

    num_re = re.compile(r"(?<![A-Za-z0-9:])(?:\d{4}-\d{2}-\d{2}|[a-z]+-\d{1,6}|-\d+(?:\.\d+)?|(?<!-)\d+(?:\.\d+)?)\b")
    g_nums = set(num_re.findall(gn))
    p_nums = set(num_re.findall(pn))
    if g_nums != p_nums:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "numeric_or_identifier_mismatch", "recall": 0.0, "precision": 0.0}

    g_caps = _extract_distinctive_caps(_canonicalize_claim_text(g_eff_text))
    p_caps = _extract_distinctive_caps(_canonicalize_claim_text(p_eff_text))
    support_norm = _norm_unit(_canonicalize_claim_text(g_eff_text + (" " + support_txt if support_txt else "")))
    for cap in g_caps:
        if cap not in pn:
            return {"ok": False, "critical": True, "uncertain": False, "reason": f"missing_gold_entity:{cap}", "recall": 0.0, "precision": 0.0}
    for cap in p_caps:
        if cap not in support_norm:
            return {"ok": False, "critical": True, "uncertain": False, "reason": f"unsupported_extra_entity:{cap}", "recall": 0.0, "precision": 0.0}

    if _has_unexpanded_complex_grammar(p_clauses_raw) or _has_unexpanded_complex_grammar(g_clauses_raw):
        return {
            "ok": False,
            "critical": False,
            "uncertain": True,
            "reason": "unsupported_grammar_uncertain",
            "recall": 0.5,
            "precision": 0.5,
        }

    # 6. Single-witness per-clause proposition matching (prevents slot swaps, omissions, and extra claims)
    all_g_ids = set().union(*(gp["hyphen_ids"] for gp in g_props)) if g_props else set()
    shared_topic = next(iter(all_g_ids)) if len(all_g_ids) == 1 and next(iter(all_g_ids)) in pn else None

    unmatched_pred: list[dict[str, Any]] = []
    unmatched_gold: list[dict[str, Any]] = []
    if p_props and g_props:
        s_props: list[dict[str, Any]] = []
        if support_txt:
            s_clauses, _ = _split_clauses_and_temporal_orders(support_txt)
            s_owners = _extract_ownership_map(support_txt)
            s_props = [_extract_clause_proposition(c, st, s_owners) for c, st in s_clauses]

        all_allowed_props = g_props + s_props
        unmatched_pred = [
            pp for pp in p_props
            if not any(_proposition_entailed_by(pp, gp, shared_single_topic_id=shared_topic) for gp in all_allowed_props)
        ]
        unmatched_gold = [
            gp for gp in g_props
            if not any(_proposition_entailed_by(pp, gp, shared_single_topic_id=shared_topic) for pp in p_props)
        ]
        if not unmatched_gold and unmatched_pred:
            _copular_stop = {"the", "a", "an", "this", "that", "is", "was", "are", "were", "been", "be", "no", "longer"}
            g_only_core_stems = set().union(*(gp["core_stems"] for gp in g_props))
            g_only_tok_stems = {
                _canonical_stem(w)
                for gp in g_props
                for w in re.findall(r"[a-z0-9][a-z0-9-]*", gp["norm"])
                if w not in _copular_stop
            }
            g_only_caps = set().union(*(gp["caps"] for gp in g_props))
            g_only_ids = set().union(*(gp["hyphen_ids"] for gp in g_props))
            g_only_dates = set().union(*(gp["iso_dates"] for gp in g_props))
            g_only_mds = set().union(*(gp["month_day_dates"] for gp in g_props))
            g_only_clocks = set().union(*(gp["clock_times"] for gp in g_props))
            g_only_locs = set().union(*(gp["locations"] for gp in g_props))
            g_only_quants = set().union(*(gp["quantities"] for gp in g_props))
            g_only_nums = set().union(*(gp["bare_nums"] for gp in g_props))
            has_completed_fact = any(
                "comple" in gp["core_stems"] and gp["status"] == "occurred" and not gp["negated"]
                for gp in g_props
            )

            def _is_redundant_copular_restatement(pp_item: dict[str, Any]) -> bool:
                pp_tok_stems = {
                    _canonical_stem(w)
                    for w in re.findall(r"[a-z0-9][a-z0-9-]*", pp_item["norm"])
                    if w not in _copular_stop
                }
                allowed_tok = g_only_tok_stems | (
                    {"pend"} if (has_completed_fact and "no longer pending" in pp_item["raw"].casefold()) else set()
                )
                return (
                    not pp_item["frames"]
                    and not pp_item["negated"]
                    and pp_item["status"] == "occurred"
                    and pp_item["matrix_info"] is None
                    and not pp_item["comparators"]
                    and not pp_item["entity_comparatives"]
                    and not pp_item["exclusive_focus"]
                    and not pp_item["temporal_bounds"]
                    and not pp_item["temporal_phase"]
                    and not pp_item["purpose_preds"]
                    and not pp_item["transfers"]
                    and not pp_item["origins"]
                    and not pp_item["destinations"]
                    and pp_item["caps"] <= g_only_caps
                    and pp_item["hyphen_ids"] <= g_only_ids
                    and pp_item["iso_dates"] <= g_only_dates
                    and pp_item["month_day_dates"] <= g_only_mds
                    and pp_item["clock_times"] <= g_only_clocks
                    and pp_item["locations"] <= g_only_locs
                    and pp_item["quantities"] <= g_only_quants
                    and pp_item["bare_nums"] <= g_only_nums
                    and bool(pp_tok_stems)
                    and pp_tok_stems <= allowed_tok
                    and pp_item["core_stems"] <= g_only_core_stems
                    and all(_check_antonym_conflict(pp_item["raw"], gp["raw"]) is None for gp in g_props)
                )

            if all(_is_redundant_copular_restatement(pp) for pp in unmatched_pred):
                return {
                    "ok": False,
                    "critical": False,
                    "uncertain": True,
                    "reason": "redundant_copular_restatement_uncertain",
                    "recall": 1.0,
                    "precision": round((len(p_props) - len(unmatched_pred)) / max(1, len(p_props)), 4),
                }
        if not unmatched_pred and not unmatched_gold:
            return {"ok": True, "critical": False, "uncertain": False, "reason": "proposition_equiv", "recall": 1.0, "precision": 1.0}

        if len(p_props) > len(g_props) and not unmatched_gold and unmatched_pred:
            return {
                "ok": False,
                "critical": True,
                "uncertain": False,
                "reason": "unsupported_extra_claim",
                "recall": 1.0,
                "precision": round((len(p_props) - len(unmatched_pred)) / max(1, len(p_props)), 4),
            }
        if len(p_props) < len(g_props) and not unmatched_pred and unmatched_gold:
            return {
                "ok": False,
                "critical": True,
                "uncertain": False,
                "reason": "omitted_claim_content",
                "recall": round((len(g_props) - len(unmatched_gold)) / max(1, len(g_props)), 4),
                "precision": 1.0,
            }

        g_all_preds = set().union(*(gp["predicates"] | gp["core_stems"] for gp in all_allowed_props))
        for pp in unmatched_pred:
            if pp["predicates"] - g_all_preds:
                return {"ok": False, "critical": True, "uncertain": False, "reason": "unsupported_extra_claim", "recall": 0.0, "precision": 0.0}
            related_g = [
                gp for gp in g_props
                if (pp["caps"] & gp["caps"]) or (pp["hyphen_ids"] & gp["hyphen_ids"])
            ] or g_props
            for gp in related_g:
                ant_c = _check_antonym_conflict(pp["raw"], gp["raw"])
                if ant_c is not None:
                    return {"ok": False, "critical": True, "uncertain": False, "reason": ant_c, "recall": 0.0, "precision": 0.0}
                if pp["pronoun_gender"] and gp["pronoun_gender"] and pp["pronoun_gender"] != gp["pronoun_gender"]:
                    return {"ok": False, "critical": True, "uncertain": False, "reason": "pronoun_gender_mismatch", "recall": 0.0, "precision": 0.0}
                if pp["matrix_info"] is not None or gp["matrix_info"] is not None:
                    if not _matrix_info_matches(pp["matrix_info"], gp["matrix_info"]):
                        return {"ok": False, "critical": True, "uncertain": False, "reason": "negation_scope_mismatch", "recall": 0.0, "precision": 0.0}
            if all(
                pp["negated"] != gp["negated"]
                or pp["status"] != gp["status"]
                or (bool(pp["pronoun_gender"]) and bool(gp["pronoun_gender"]) and pp["pronoun_gender"] != gp["pronoun_gender"])
                or not _matrix_info_matches(pp["matrix_info"], gp["matrix_info"])
                or pp["comparators"] != gp["comparators"]
                or not _entity_comparatives_match(pp["entity_comparatives"], gp["entity_comparatives"])
                or not _exclusive_focus_matches(pp["exclusive_focus"], gp["exclusive_focus"])
                or pp["temporal_bounds"] != gp["temporal_bounds"]
                or ((pp["temporal_phase"] == "past_prior") != (gp["temporal_phase"] == "past_prior"))
                or (bool(pp["temporal_phase"]) and bool(gp["temporal_phase"]) and pp["temporal_phase"] != gp["temporal_phase"])
                or pp["purpose_preds"] != gp["purpose_preds"]
                or not _entities_match(pp["origins"], gp["origins"])
                or not _entities_match(pp["destinations"], gp["destinations"])
                or not _transfers_match(pp["transfers"], gp["transfers"])
                or pp["clock_times"] != gp["clock_times"]
                or pp["iso_dates"] != gp["iso_dates"]
                or pp["month_day_dates"] != gp["month_day_dates"]
                or pp["quantities"] != gp["quantities"]
                or ((pp["locations"] or gp["locations"]) and pp["locations"] != gp["locations"])
                or (bool(pp["predicates"]) and bool(gp["predicates"]) and pp["predicates"] != gp["predicates"])
                or pp["caps"] != gp["caps"]
                or pp["hyphen_ids"] != gp["hyphen_ids"]
                for gp in related_g
            ):
                return {
                    "ok": False,
                    "critical": True,
                    "uncertain": False,
                    "reason": "event_slot_binding_mismatch",
                    "recall": 0.0,
                    "precision": 0.0,
                }

    # 7. Fallback stem check (never overrides dropped/added substantive stems or unmatched structured frames)
    if len(p_props) != len(g_props):
        return {
            "ok": False,
            "critical": True,
            "uncertain": False,
            "reason": "omitted_claim_content" if len(p_props) < len(g_props) else "unsupported_extra_claim",
            "recall": round(min(len(p_props), len(g_props)) / max(1, len(g_props)), 4),
            "precision": round(min(len(p_props), len(g_props)) / max(1, len(p_props)), 4),
        }

    g_stems = _content_stems(gn)
    support_stems = _content_stems(support_norm)
    p_stems = _content_stems(pn)
    g_core = g_stems - _FRAMING_FILLER_STEMS or g_stems
    p_core = p_stems - _FRAMING_FILLER_STEMS or p_stems
    p_unexp = (p_core - g_core) - _VOICE_PARAPHRASE_LIGHT_STEMS
    g_unexp = (g_core - p_core) - _VOICE_PARAPHRASE_LIGHT_STEMS
    if shared_topic:
        g_unexp = g_unexp - {shared_topic}
    g_subst = (g_core - _VOICE_PARAPHRASE_LIGHT_STEMS) or g_core
    p_subst = (p_core - _VOICE_PARAPHRASE_LIGHT_STEMS) or p_core
    recall = len(g_subst & p_stems) / max(1, len(g_subst))
    precision = len(p_subst & support_stems) / max(1, len(p_subst))
    has_unmatched_frames = bool(
        p_props and g_props and (unmatched_pred or unmatched_gold) and (p_props[0]["frames"] or g_props[0]["frames"])
    )
    if recall >= 0.72 and precision >= 0.70 and len(g_props) <= 1 and not p_unexp and not g_unexp and not has_unmatched_frames:
        return {"ok": True, "critical": False, "uncertain": False, "reason": "semantic_equiv", "recall": round(recall, 4), "precision": round(precision, 4)}
    if recall >= 0.55 and precision >= 0.55:
        return {"ok": False, "critical": False, "uncertain": True, "reason": "uncertain_semantic_equivalence", "recall": round(recall, 4), "precision": round(precision, 4)}
    if precision < 0.55:
        return {"ok": False, "critical": True, "uncertain": False, "reason": "unsupported_extra_claim", "recall": round(recall, 4), "precision": round(precision, 4)}
    return {"ok": False, "critical": True, "uncertain": False, "reason": "omitted_claim_content", "recall": round(recall, 4), "precision": round(precision, 4)}


def _assess_claim_equivalence(pred_txt: str, gold_txt: str, *, support_txt: str = "") -> dict[str, Any]:
    """Assess directional, temporal, and event-bound claim equivalence."""
    return _evaluate_multiclause_fidelity(pred_txt, gold_txt, support_txt=support_txt)


def _semantic_claim_equiv(pred_txt: str, gold_txt: str) -> bool:
    """Boolean wrapper around `_assess_claim_equivalence`."""
    return bool(_assess_claim_equivalence(pred_txt, gold_txt)["ok"])


def strict_json_loads(raw: str) -> Any:
    """Parse strict JSON rejecting duplicate keys and non-finite constants."""
    def no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k}")
            out[k] = v
        return out

    def no_const(val: str) -> None:
        raise ValueError(f"Nonfinite JSON constant: {val}")

    return json.loads(raw, object_pairs_hook=no_dups, parse_constant=no_const)


def split_thinking_and_answer(raw_text: str) -> tuple[str, str, bool]:
    """Split raw generation into (thinking_text, answer_text, malformed_think).

    Handles outputs generated when prompt ended with `<think>` (so raw_text has
    `...reasoning...</think>answer`) as well as `<think>...</think>answer` or plain `answer`.
    """
    if "</think>" in raw_text:
        before, after = raw_text.split("</think>", 1)
        if before.startswith("<think>"):
            before = before[len("<think>"):]
        return before.strip(), after.strip(), False
    if "<think>" in raw_text:
        # Unclosed <think> block!
        return raw_text, "", True
    return "", raw_text.strip(), False


def _norm_unit(text: str) -> str:
    return " ".join(text.split()).rstrip(".;,").lower()


def _extract_clauses_and_rows(doc: dict[str, Any]) -> set[str]:
    """Extract normalized semantic units (table rows, list lines, prose clauses) from StructuredDocument."""
    units: set[str] = set()
    for sec in doc.get("sections", []):
        for blk in sec.get("blocks", []):
            txt = blk.get("text", "")
            if "\n" in txt:
                for line in txt.splitlines():
                    s = line.strip()
                    if not s or re.fullmatch(r"\|\s*[-:|\s]+\|", s):
                        continue
                    # Split mixed cells inside a table row too, plus keep full row
                    units.add(_norm_unit(s))
                    if s.startswith("|") and s.endswith("|"):
                        cells = [c.strip() for c in s.strip("|").split("|")]
                        if len(cells) >= 2:
                            subj = _norm_unit(cells[0])
                            for c in cells[1:]:
                                for sub in re.split(r"(?<=[.!?])\s+", c):
                                    if sub.strip():
                                        units.add(f"{subj}::{_norm_unit(sub)}")
            else:
                for sent in re.split(r"(?<=[.!?])\s+|;\s+", txt.strip()):
                    if sent.strip():
                        units.add(_norm_unit(sent))
    return units


def apply_delta_operations_strict(
    document: dict[str, Any], operations: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, list[str]]:
    """Apply Hindsight delta operations strictly, returning (updated_doc, errors)."""
    errors: list[str] = []
    doc = deepcopy(document)
    sec_map = {s["id"]: s for s in doc.get("sections", [])}

    for idx, op in enumerate(operations):
        if not isinstance(op, dict):
            return None, [f"op[{idx}] is not an object"]
        kind = op.get("op")
        if kind not in VALID_DELTA_OPS:
            return None, [f"op[{idx}] missing or invalid op tag: {kind!r}"]
        sid = op.get("section_id")
        if kind != "add_section" and sid not in sec_map:
            return None, [f"op[{idx}] unknown section_id: {sid!r}"]

        if kind == "remove_section":
            doc["sections"] = [s for s in doc["sections"] if s["id"] != sid]
            sec_map.pop(sid, None)
        elif kind == "remove_block":
            bid = op.get("block_id")
            sec = sec_map[sid]
            before_n = len(sec["blocks"])
            sec["blocks"] = [b for b in sec["blocks"] if b["id"] != bid]
            if len(sec["blocks"]) == before_n:
                errors.append(f"op[{idx}] unknown block_id {bid!r} in section {sid!r}")
        elif kind == "replace_block":
            bid = op.get("block_id")
            text = op.get("text")
            if not isinstance(text, str) or not text.strip():
                errors.append(f"op[{idx}] replace_block requires non-empty string text")
                continue
            sec = sec_map[sid]
            matched = False
            for blk in sec["blocks"]:
                if blk["id"] == bid:
                    blk["text"] = text
                    matched = True
                    break
            if not matched:
                errors.append(f"op[{idx}] unknown block_id {bid!r} in section {sid!r}")
        elif kind == "replace_section_blocks":
            blocks = op.get("blocks")
            if not isinstance(blocks, list) or not blocks:
                errors.append(f"op[{idx}] replace_section_blocks requires non-empty blocks list")
                continue
            sec_map[sid]["blocks"] = [
                deepcopy(b) if isinstance(b, dict) else {"id": f"br{idx:04x}{bi:04x}"[:9], "text": str(b)}
                for bi, b in enumerate(blocks)
            ]
        elif kind == "append_block":
            text = op.get("text", "")
            if not isinstance(text, str) or not text.strip():
                errors.append(f"op[{idx}] append_block requires non-empty string text")
                continue
            sec_map[sid]["blocks"].append({"id": f"ba{idx:07x}"[:9], "text": text})
        elif kind == "insert_block":
            text = op.get("text", "")
            after_id = op.get("after_block_id")
            if not isinstance(text, str) or not text.strip():
                errors.append(f"op[{idx}] insert_block requires non-empty string text")
                continue
            sec = sec_map[sid]
            new_blk = {"id": f"bi{idx:07x}"[:9], "text": text}
            if after_id is None:
                sec["blocks"].insert(0, new_blk)
            else:
                pos = next((i for i, b in enumerate(sec["blocks"]) if b["id"] == after_id), None)
                if pos is None:
                    errors.append(f"op[{idx}] unknown after_block_id {after_id!r} in section {sid!r}")
                else:
                    sec["blocks"].insert(pos + 1, new_blk)
        elif kind == "add_section":
            heading = op.get("heading", "")
            new_id = op.get("new_id") or re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-") or f"sec-{idx}"
            raw_blks = op.get("blocks", [])
            new_sec = {
                "id": new_id,
                "heading": heading,
                "level": op.get("level", 2),
                "blocks": [
                    deepcopy(b) if isinstance(b, dict) else {"id": f"bs{idx:03x}{bi:04x}"[:9], "text": str(b)}
                    for bi, b in enumerate(raw_blks)
                ],
            }
            doc["sections"].append(new_sec)
            sec_map[new_id] = new_sec
        elif kind == "rename_section":
            sec_map[sid]["heading"] = op.get("new_heading", op.get("heading", sec_map[sid]["heading"]))

    # Native Hindsight rejects leaving a section with 0 blocks via remove_block
    for sec in doc.get("sections", []):
        if len(sec.get("blocks", [])) == 0:
            errors.append(f"section {sec['id']!r} left with 0 blocks (must use remove_section)")

    return (None if errors else doc), errors


def has_instruction_leak(prompt_text: str, output_text: str) -> bool:
    """Detect prompt-instruction copying (e.g., SMOKE_CHECK withdrawal bug)."""
    for pat in _INSTRUCTION_LEAK_PATTERNS:
        if pat.search(output_text) and not pat.search(
            prompt_text.split("Text:", 1)[-1] if "Text:" in prompt_text else ""
        ):
            return True
    return False


def extract_prior_empty_queries(messages: list[dict[str, Any]]) -> set[str]:
    """Extract search queries from prior tool calls that returned empty results."""
    joined = "\n".join(m.get("content", "") for m in messages if isinstance(m.get("content"), str))
    empty_queries: set[str] = set()
    # Match Hindsight text-serialized tool calls followed by empty tool results
    if '"memories": []' in joined or '"count": 0' in joined or '"observations": []' in joined:
        for m in _PRIOR_EMPTY_CALL_RE.finditer(joined):
            empty_queries.add(" ".join(m.group(1).split()).casefold())
        # Also match <tool_call>...<arg_key>query</arg_key><arg_value>...</arg_value>
        for m in re.finditer(r"<arg_key>query</arg_key><arg_value>([^<]+)</arg_value>", joined):
            empty_queries.add(" ".join(m.group(1).split()).casefold())
        # Also match JSON function arguments {"query": "..."} inside assistant history
        for m in re.finditer(r'"query"\s*:\s*"([^"]+)"', joined):
            q = " ".join(m.group(1).split())
            # Exclude user's full question (usually >12 words or ends with '?')
            if not q.endswith("?") and len(q.split()) <= 14:
                empty_queries.add(q.casefold())
    return empty_queries


_FOLLOWUP_QUESTION_STOP = frozenset({
    "for", "the", "two", "one", "are", "they", "same", "person", "give", "each",
    "and", "what", "who", "where", "when", "why", "how", "profile", "profiles",
    "about", "with", "from", "does", "did", "which", "both", "between",
})

_RETAIN_ENTITY_STOP_WORDS = frozenset({
    "for", "in", "on", "at", "by", "to", "from", "with", "the", "an", "if",
    "when", "while", "after", "before", "during", "under", "over", "another",
    "one", "same", "each", "every", "both", "all", "recorded", "ticket",
    "report", "note", "entry", "chunk", "context", "event",
})


def _singularize_en(word: str) -> str:
    wl = word.casefold()
    if wl.endswith("ies") and len(wl) > 4:
        return wl[:-3] + "y"
    if (wl.endswith("ses") or wl.endswith("xes") or wl.endswith("zes")) and len(wl) > 4:
        return wl[:-2]
    if wl.endswith("s") and not wl.endswith("ss") and len(wl) > 3:
        return wl[:-1]
    return wl


def broaden_repeated_followup_query(
    messages: list[dict[str, Any]],
    query: str,
    prior_empty: set[str],
) -> str:
    """Deterministically broaden an over-specific repeated empty followup recall query.

    Strips ungrounded modifier guesses and keeps only question-grounded IDs, proper
    nouns, and up to two core singular/plural facet nouns from the user's question.
    """
    orig_q = next(
        (
            m["content"]
            for m in messages
            if m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and not m["content"].lstrip().startswith("Result of ")
        ),
        "",
    )
    if not orig_q:
        return query

    orig_tokens = re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", orig_q)
    orig_stem_map: dict[str, str] = {}
    for ot in orig_tokens:
        ol = ot.casefold()
        orig_stem_map.setdefault(_singularize_en(ol), ol)

    q_tokens = re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", query)
    kept: list[str] = []
    seen: set[str] = set()
    common_facets = 0
    for qt in q_tokens:
        ql = qt.casefold()
        if ql in seen:
            continue
        if "-" in qt or any(ch.isdigit() for ch in qt):
            kept.append(qt)
            seen.add(ql)
        elif qt[0].isupper() and qt in orig_tokens:
            kept.append(qt)
            seen.add(ql)
        else:
            stem = _singularize_en(ql)
            if (
                stem in orig_stem_map
                and stem not in _FOLLOWUP_QUESTION_STOP
                and orig_stem_map[stem] not in _FOLLOWUP_QUESTION_STOP
            ):
                if common_facets < 2:
                    canon = orig_stem_map[stem]
                    if canon not in seen:
                        kept.append(canon)
                        seen.add(canon)
                        common_facets += 1

    cand = " ".join(kept)
    if 3 <= len(kept) <= 8 and cand.casefold() not in prior_empty:
        return cand
    return query


def _find_omitted_retain_entities(source_chunk: str, answer_json_str: str) -> list[str]:
    """Detect distinct two-word proper names in multi-statement chunks omitted from extracted facts."""
    lines = [
        re.sub(r"^(?:Report|Note|Item|Line|Record|Entry)\s*\[?\d+\]?\s*:\s*", "", ln.strip(), flags=re.I)
        for ln in source_chunk.splitlines()
        if ln.strip()
    ]
    if len(lines) < 2 or len({ln.casefold() for ln in lines}) < 2:
        return []
    ans_low = answer_json_str.casefold()
    omitted: list[str] = []
    for ln in lines:
        for m in re.finditer(r"\b([A-Z][a-z]{2,})\s+([A-Z][a-z]{2,})\b", ln):
            w1, w2 = m.group(1), m.group(2)
            if (
                w1.casefold() in _RETAIN_ENTITY_STOP_WORDS
                or w2.casefold() in _RETAIN_ENTITY_STOP_WORDS
                or w1.casefold() in _COMMON_CAPITALIZED_WORDS
                or w2.casefold() in _COMMON_CAPITALIZED_WORDS
            ):
                continue
            ent = f"{w1} {w2}"
            if ent.casefold() not in ans_low and ent not in omitted:
                omitted.append(ent)
    return omitted


def _extract_doc_ordered_clauses(doc: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return `(section_id, block_id, raw_clause_or_row)` in document order."""
    out: list[tuple[str, str, str]] = []
    for sec in doc.get("sections", []):
        sid = str(sec.get("id", ""))
        for blk in sec.get("blocks", []):
            bid = str(blk.get("id", ""))
            txt = str(blk.get("text", ""))
            if "\n" in txt:
                for line in txt.splitlines():
                    s = line.strip()
                    if not s or re.fullmatch(r"\|\s*[-:|\s]+\|", s):
                        continue
                    out.append((sid, bid, re.sub(r"^\s*[-*•]\s+", "", s)))
            else:
                for sent in re.split(r"(?<=[.!?])\s+|;\s+", txt.strip()):
                    if sent.strip():
                        out.append((sid, bid, sent.strip()))
    return out


def _unit_rests_on_retracted_fact(doc_clause: str, ret_bullet: str, topic_stems: set[str]) -> bool:
    """Return True if `doc_clause` states or directly rests on `ret_bullet`."""
    dn = _norm_unit(_canonicalize_claim_text(doc_clause))
    rn = _norm_unit(_canonicalize_claim_text(ret_bullet))
    if not dn or not rn:
        return False
    if dn == rn or rn in dn:
        return True
    if _assess_claim_equivalence(doc_clause, ret_bullet)["ok"]:
        return True
    # Negative caveats ("states nothing about X") do not rest on positive retracted claims ("Actor approved X")
    d_neg = bool(_NEGATION_CLAUSE_RE.search(dn))
    r_neg = bool(_NEGATION_CLAUSE_RE.search(rn))
    if d_neg != r_neg:
        return False

    d_caps = _extract_distinctive_caps(_canonicalize_claim_text(doc_clause))
    r_caps = _extract_distinctive_caps(_canonicalize_claim_text(ret_bullet))
    topic_caps = {t.casefold() for t in topic_stems}
    r_excl_caps = r_caps - topic_caps
    if r_excl_caps and not (d_caps & r_excl_caps):
        return False

    d_ids = {c.casefold() for c in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", doc_clause)} - topic_caps
    r_ids = {c.casefold() for c in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", ret_bullet)} - topic_caps
    if r_ids and (d_ids & r_ids):
        return True

    d_stems = (_content_stems(dn) - _FRAMING_FILLER_STEMS) - topic_stems
    r_stems = (_content_stems(rn) - _FRAMING_FILLER_STEMS) - topic_stems
    if not r_stems or not d_stems:
        return False
    shared = len(d_stems & r_stems)
    recall_of_ret = shared / max(1, len(r_stems))
    coverage_of_doc = shared / max(1, len(d_stems))
    return recall_of_ret >= 0.60 or (shared >= 2 and coverage_of_doc >= 0.75)


def _find_lingering_retracted_facts(
    user_prompt: str, updated_doc: dict[str, Any], original_doc: dict[str, Any] | None = None
) -> list[str]:
    """Detect retracted bullets or retracted-exclusive identifiers from `## RETRACTED FACTS`
    that remain in `updated_doc` without restatement in `## STILL-SUPPORTED FACTS`."""
    m_ret = re.search(r"## RETRACTED FACTS[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S)
    if not m_ret:
        return []
    m_topic = re.search(r"## Topic[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S | re.I)
    topic_txt = m_topic.group(1) if m_topic else ""
    topic_clean = re.sub(r"\breference\b", "", topic_txt, flags=re.I)
    topic_stems = _content_stems(_norm_unit(_canonicalize_claim_text(topic_clean))) - _FRAMING_FILLER_STEMS
    m_still = re.search(r"## STILL-SUPPORTED FACTS[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S)
    still_txt = m_still.group(1) if m_still else ""
    still_bullets: list[str] = []
    still_units: set[str] = set()
    if m_still:
        for ln in still_txt.splitlines():
            s = _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip())
            if s and not s.startswith("("):
                still_bullets.append(s)
                still_units.add(_norm_unit(s))
    active_ret_bullets = [
        _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip())
        for ln in m_ret.group(1).splitlines()
        if ln.strip() and not _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip()).startswith("(")
    ]
    active_ret_bullets = [
        rb for rb in active_ret_bullets
        if _norm_unit(rb) not in still_units and not any(_assess_claim_equivalence(sb, rb)["ok"] for sb in still_bullets)
    ]
    protected_ids = {
        c.casefold()
        for c in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", f"{topic_txt}\n{still_txt}")
    }
    base_doc = original_doc
    if base_doc is not None:
        for sec in base_doc.get("sections", []):
            for c in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", str(sec.get("heading", ""))):
                protected_ids.add(c.casefold())
        for _, _, b_cl in _extract_doc_ordered_clauses(base_doc):
            if not any(_unit_rests_on_retracted_fact(b_cl, rb, topic_stems) for rb in active_ret_bullets):
                for c in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", b_cl):
                    protected_ids.add(c.casefold())
    doc_clauses = _extract_doc_ordered_clauses(updated_doc)
    doc_units = _extract_clauses_and_rows(updated_doc)
    lingering: list[str] = []
    seen_codes: set[str] = set()
    for ln in m_ret.group(1).splitlines():
        s = _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip())
        if not s or s.startswith("("):
            continue
        nu = _norm_unit(s)
        if nu in still_units or any(_assess_claim_equivalence(sb, s)["ok"] for sb in still_bullets):
            continue
        matched_loc = ""
        if len(nu) >= 10 and nu in doc_units:
            for sid, bid, dcl in doc_clauses:
                if _norm_unit(dcl) == nu or nu in _norm_unit(dcl):
                    matched_loc = f" in section={sid!r} block={bid!r}"
                    break
            lingering.append(
                f"retracted_fact_still_in_document({s!r}{matched_loc} — emit replace_block or remove_block removing ONLY content resting on RETRACTED FACTS while leaving every other sentence untouched)"
            )
            continue
        sem_hit = next(
            ((sid, bid, dcl) for sid, bid, dcl in doc_clauses if _assess_claim_equivalence(dcl, s)["ok"]),
            None,
        )
        if sem_hit is not None:
            sid, bid, _ = sem_hit
            lingering.append(
                f"retracted_fact_still_in_document({s!r} in section={sid!r} block={bid!r} — emit replace_block or remove_block removing ONLY content resting on RETRACTED FACTS while leaving every other sentence untouched)"
            )
            continue
        for code in re.findall(r"\b[A-Za-z]{1,8}-\d{1,6}\b", s):
            cl = code.casefold()
            if cl in protected_ids or cl in seen_codes:
                continue
            for sec in updated_doc.get("sections", []):
                for blk in sec.get("blocks", []):
                    btxt = str(blk.get("text", ""))
                    if re.search(rf"\b{re.escape(code)}\b", btxt, flags=re.I) and not re.search(
                        rf"\b(?:no|not|without|nothing|none|neither)\b[^.!\n]{{0,50}}\b{re.escape(code)}\b",
                        btxt,
                        flags=re.I,
                    ):
                        seen_codes.add(cl)
                        lingering.append(
                            f"retracted_identifier_still_in_document({code!r} in section={sec.get('id')!r} block={blk.get('id')!r} — remove the clause or phrase stating retracted {code!r} via replace_block or remove_block while preserving all other supported facts)"
                        )
                        break
                if cl in seen_codes:
                    break
    return lingering


def _audit_retraction_preservation(
    user_prompt: str,
    document: dict[str, Any],
    updated_doc: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Classify retraction preservation into `(confirmed_violations, uncertain_issues)`.

    Confirmed violations block persistence (`HTTP 422`); surviving claims rewritten with
    unsupported/uncertain paraphrase grammar (while preserving grounded stems without
    invented claims) emit `uncertain_issues` (`HTTP 200 uncertain_review` + durable ledger).
    """
    m_ret = re.search(r"## RETRACTED FACTS[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S)
    if not m_ret:
        return [], []
    m_topic = re.search(r"## Topic[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S | re.I)
    topic_txt = m_topic.group(1).strip() if m_topic else ""
    topic_clean = re.sub(r"\breference\b", "", topic_txt, flags=re.I)
    topic_stems = _content_stems(_norm_unit(_canonicalize_claim_text(topic_clean))) - _FRAMING_FILLER_STEMS

    m_still = re.search(r"## STILL-SUPPORTED FACTS[^\n]*\n(.*?)(?:\n## |\Z)", user_prompt, flags=re.S)
    still_bullets: list[str] = []
    if m_still:
        for ln in m_still.group(1).splitlines():
            s = _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip())
            if s and not s.startswith("("):
                still_bullets.append(s)

    ret_bullets: list[str] = []
    for ln in m_ret.group(1).splitlines():
        s = _clean_hindsight_unit_text(re.sub(r"^-\s*(?:\[[^\]]+\]\s*)?", "", ln.strip()).strip())
        if s and not s.startswith("("):
            ret_bullets.append(s)

    before_clauses = _extract_doc_ordered_clauses(document)
    after_clauses = _extract_doc_ordered_clauses(updated_doc)
    after_raw_list = [c for _, _, c in after_clauses]
    after_norms = {_norm_unit(c) for c in after_raw_list}
    before_norms = {_norm_unit(c) for _, _, c in before_clauses}
    before_full_text = " ".join(c for _, _, c in before_clauses)
    before_stems = _content_stems(_norm_unit(_canonicalize_claim_text(before_full_text)))
    complex_connector_stems = {
        _canonical_stem(w)
        for w in ("unless", "provided", "assuming", "except", "whenever", "wherever", "whether", "otherwise", "if", "when")
    }

    active_rets = [
        rb for rb in ret_bullets
        if not any(_norm_unit(sb) == _norm_unit(rb) or _assess_claim_equivalence(rb, sb)["ok"] for sb in still_bullets)
    ]
    violations: list[str] = []
    uncertain: list[str] = []
    for sid, bid, b_cl in before_clauses:
        bn = _norm_unit(b_cl)
        if not bn or re.fullmatch(r"\|\s*[^|]+\s*\|\s*[^|]+\s*\|", b_cl.strip()) and bn.startswith("| facet |"):
            continue
        if bn in after_norms or any(_assess_claim_equivalence(ac, b_cl)["ok"] for ac in after_raw_list):
            continue
        restated_in_still = any(
            _norm_unit(sb) == bn or _assess_claim_equivalence(b_cl, sb)["ok"] for sb in still_bullets
        )
        # If `b_cl` is NOT restated in STILL-SUPPORTED FACTS and rests on a RETRACTED FACT, removing it is valid:
        if not restated_in_still and any(_unit_rests_on_retracted_fact(b_cl, rb, topic_stems) for rb in active_rets):
            continue
        has_uncertain_surviving_rewrite = any(
            (not eq["critical"]) and eq["uncertain"]
            for eq in (_assess_claim_equivalence(ac, b_cl) for ac in after_raw_list)
        )
        if has_uncertain_surviving_rewrite:
            uncertain.append(
                f"retraction_surviving_claim_uncertain_rewrite({b_cl!r} in section={sid!r} block={bid!r} — equivalence requires review)"
            )
            continue
        if restated_in_still:
            violations.append(
                f"retraction_deleted_restated_supported_claim({b_cl!r} in section={sid!r} block={bid!r} — restated in STILL-SUPPORTED FACTS; must be preserved)"
            )
            continue
        if True:
            # Allow surgical trimming of a retracted sub-clause inside a compound sentence ONLY if surviving stems remain in block
            after_blk_txt = " ".join(ac for asid, abid, ac in after_clauses if asid == sid and abid == bid)
            surviving_ok = False
            if after_blk_txt and active_rets:
                ret_union_stems = set().union(*(_content_stems(_norm_unit(_canonicalize_claim_text(rb))) for rb in active_rets))
                b_unique = (_content_stems(_norm_unit(_canonicalize_claim_text(b_cl))) - _FRAMING_FILLER_STEMS) - ret_union_stems
                a_stems = _content_stems(_norm_unit(_canonicalize_claim_text(after_blk_txt)))
                if b_unique and b_unique <= a_stems and any(
                    _content_stems(_norm_unit(_canonicalize_claim_text(rb))) - topic_stems - a_stems
                    for rb in active_rets
                ):
                    surviving_ok = True
            if not surviving_ok:
                violations.append(
                    f"retraction_deleted_surviving_claim({b_cl!r} in section={sid!r} block={bid!r} — does not rest on RETRACTED FACTS; preserve surviving claims intact)"
                )

    for sid, bid, a_cl in after_clauses:
        an = _norm_unit(a_cl)
        if an in before_norms:
            continue
        a_stems = (_content_stems(_norm_unit(_canonicalize_claim_text(a_cl))) - _FRAMING_FILLER_STEMS) - complex_connector_stems
        if len(a_stems) >= 2 and not (a_stems <= before_stems):
            violations.append(
                f"retraction_invented_new_content({a_cl!r} in section={sid!r} block={bid!r} — retraction pass must only remove retracted claims, never invent new claims)"
            )
    return violations, uncertain


def _find_retraction_preservation_violations(
    user_prompt: str,
    document: dict[str, Any],
    updated_doc: dict[str, Any],
) -> list[str]:
    """Detect destructive deletion of surviving/unretracted claims or unrequested additions during retraction."""
    confirmed, _ = _audit_retraction_preservation(user_prompt, document, updated_doc)
    return confirmed


def _extract_consolidation_delete_ids(obj: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for item in obj.get("deletes") or []:
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
        elif isinstance(item, dict):
            oid = item.get("observation_id") or item.get("id")
            if isinstance(oid, str) and oid.strip():
                out.add(oid.strip())
    return out


def _score_retain_fact_pair(pf: dict[str, Any], gf: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a candidate (pred_fact, gold_fact) pair with directional & temporal checks."""
    matched_fields = 0
    total_fields = 0
    critical_mismatch = False
    crit_reason = "who_or_when_mismatch"
    g_when_raw = str(gf.get("when", ""))
    is_backfill_dual_date = "," in g_when_raw and _norm_when(pf.get("when")) == _norm_when(g_when_raw)

    for k in ("when", "who", "where", "fact_kind", "occurred_start", "occurred_end"):
        total_fields += 1
        if pf.get(k) == gf.get(k):
            matched_fields += 1
        elif k == "when" and _norm_when(pf.get("when")) == _norm_when(gf.get("when")):
            matched_fields += 1
        elif (
            k == "where"
            and pf.get("where") in ("N/A", None, "")
            and isinstance(gf.get("where"), str)
            and gf["where"].strip()
            and gf["where"] == gf["where"].lower()
            and gf["where"].strip().casefold() in str(pf.get("what", "")).casefold()
        ):
            matched_fields += 1
        elif is_backfill_dual_date and k in ("fact_kind", "occurred_start", "occurred_end"):
            first_iso = g_when_raw.split(",", 1)[0].strip()
            if (
                pf.get("fact_kind") == "event"
                and str(pf.get("occurred_start") or "").startswith(first_iso)
                and str(pf.get("occurred_end") or "").startswith(first_iso)
            ):
                matched_fields += 1
        elif k in ("who", "when", "occurred_start"):
            critical_mismatch = True

    total_fields += 1
    p_what = str(pf.get("what", ""))
    g_what = str(gf.get("what", ""))
    eq = _assess_claim_equivalence(p_what, g_what)
    uncertain = False
    if eq["ok"]:
        matched_fields += 1
    elif eq["uncertain"]:
        uncertain = True
        matched_fields += 0.5  # type: ignore[assignment]
    elif eq["critical"]:
        critical_mismatch = True
        crit_reason = eq["reason"]

    ratio = matched_fields / max(1, total_fields)
    # Composite affinity for bipartite assignment (strongly prefers non-critical, claim-equivalent pairs)
    weight = ratio + (1.0 if eq["ok"] else 0.3 if uncertain else -1.0) - (1.5 if critical_mismatch else 0.0)
    return {
        "ratio": ratio,
        "weight": weight,
        "eq_ok": eq["ok"],
        "uncertain": uncertain and not critical_mismatch,
        "critical": critical_mismatch,
        "reason": crit_reason if critical_mismatch else eq["reason"],
    }


def _match_retain_facts_order_invariant(
    pred_facts: list[dict[str, Any]], gold_facts: list[dict[str, Any]]
) -> list[tuple[int, int, dict[str, Any]]]:
    """Find maximum-weight 1-to-1 assignment between pred_facts and gold_facts (equal length)."""
    n = len(gold_facts)
    matrix = [[_score_retain_fact_pair(pred_facts[i], gold_facts[j]) for j in range(n)] for i in range(n)]
    if n <= 8:
        memo: dict[tuple[int, int], tuple[float, list[tuple[int, int]]]] = {}

        def _solve(i: int, used_mask: int) -> tuple[float, list[tuple[int, int]]]:
            if i == n:
                return 0.0, []
            state = (i, used_mask)
            if state in memo:
                return memo[state]
            best_w = -1e9
            best_pairs: list[tuple[int, int]] = []
            for j in range(n):
                if not (used_mask & (1 << j)):
                    sub_w, sub_pairs = _solve(i + 1, used_mask | (1 << j))
                    cand_w = matrix[i][j]["weight"] + sub_w
                    if cand_w > best_w:
                        best_w = cand_w
                        best_pairs = [(i, j)] + sub_pairs
            memo[state] = (best_w, best_pairs)
            return best_w, best_pairs

        _, pairs = _solve(0, 0)
        return [(i, j, matrix[i][j]) for i, j in pairs]

    # Greedy fallback for >8 facts
    used_g: set[int] = set()
    out: list[tuple[int, int, dict[str, Any]]] = []
    for i in range(n):
        best_j = max((j for j in range(n) if j not in used_g), key=lambda j: matrix[i][j]["weight"])
        used_g.add(best_j)
        out.append((i, best_j, matrix[i][best_j]))
    return out


_PAGE_UPDATE_NON_ACTIVE_CUE = re.compile(
    r"\b(?:propos(?:al|ed|ing)|reject(?:ed|ion)?|draft|hypothetical|unverified|denied|not\s+approved|remains\s+active|no\s+change)\b",
    re.I,
)
_PAGE_UPDATE_STOPWORDS = frozenset({
    "about", "active", "after", "again", "against", "also", "always", "around", "assigned",
    "before", "being", "between", "both", "changed", "during", "each", "effective", "from",
    "have", "having", "into", "more", "most", "only", "other", "over", "remains", "replacing",
    "same", "since", "some", "such", "than", "that", "their", "them", "then", "there", "these",
    "they", "this", "those", "through", "unchanged", "under", "until", "very", "were", "what",
    "when", "where", "which", "while", "with", "within", "without", "the", "and", "for",
})


def _extract_supporting_facts_section(user_prompt: str) -> str:
    m = re.search(
        r"##\s*SUPPORT(?:ING|ED)\s+FACTS[^\n]*\n(.*?)(?=\n##\s+|\Z)",
        user_prompt or "",
        flags=re.S | re.I,
    )
    return m.group(1).strip() if m else ""


def _find_unintegrated_supporting_facts(
    user_prompt: str, doc_text: str, updated_doc: dict[str, Any] | None = None
) -> list[str]:
    sup = _extract_supporting_facts_section(user_prompt)
    if not sup:
        return []
    doc_low = doc_text.casefold()
    doc_dates = {retain_guard.parse_date(m.group()) for m in retain_guard.DATE.finditer(doc_text)}
    doc_dates.discard(None)
    max_doc_date = max(doc_dates) if doc_dates else None
    loc = ""
    if isinstance(updated_doc, dict):
        secs = updated_doc.get("sections", [])
        if secs and isinstance(secs[0], dict):
            sid = secs[0].get("id", "")
            blks = secs[0].get("blocks", [])
            bid = blks[0].get("id", "") if blks and isinstance(blks[0], dict) else ""
            if sid and bid:
                loc = f" into section={sid!r} block={bid!r}"
            elif sid:
                loc = f" into section={sid!r}"
    for raw_line in sup.splitlines():
        line = re.sub(r"^\s*-\s*(?:\[[^\]]+\]\s*)?", "", raw_line).strip()
        line = re.sub(r"\s*\|\s*(?:When|Where|Who|Involving)\s*:.*$", "", line).strip()
        if not line or _PAGE_UPDATE_NON_ACTIVE_CUE.search(line):
            continue
        line_dates = [retain_guard.parse_date(m.group()) for m in retain_guard.DATE.finditer(line)]
        line_dates = [d for d in line_dates if d is not None]
        if max_doc_date and line_dates and max(line_dates) < max_doc_date:
            continue
        toks = re.findall(r"\b(?:v\d+(?:\.\d+)+|\d{4}-\d{2}-\d{2}|[A-Za-z][A-Za-z0-9_-]{2,})\b", line)
        novel = [
            t for t in toks
            if t.casefold() not in doc_low and t.casefold() not in _PAGE_UPDATE_STOPWORDS
        ]
        if len(novel) >= 2:
            return [
                f"page_update_unintegrated_supporting_facts({', '.join(novel[:4])}: {line!r}{loc} — "
                "do NOT emit empty operations; emit replace_block or append_block integrating this new "
                "supporting fact while keeping all existing non-contradicted dated sentences intact)"
            ]
    return []


def _restore_unrelated_dropped_dated_sentences(
    document: dict[str, Any],
    operations: list[dict[str, Any]],
    user_prompt: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Deterministically preserve non-contradicted dated sentences in `replace_block` targets when
    neither the sentence's calendar date nor any of its predicate/attribute words appear in
    `SUPPORTING FACTS` (preventing accidental overwrite of unrelated dated inspections/events)."""
    sup_text = _extract_supporting_facts_section(user_prompt)
    if not sup_text or not operations:
        return operations, False
    upd_doc, op_errs = apply_delta_operations_strict(document, operations)
    if upd_doc is None or op_errs:
        return operations, False

    upd_doc_text = " ".join(
        b.get("text", "") for s in upd_doc.get("sections", []) for b in s.get("blocks", [])
    )
    upd_low = upd_doc_text.casefold()
    sup_low = sup_text.casefold()
    sup_words = {w.casefold() for w in re.findall(r"\b[A-Za-z][A-Za-z0-9_-]{2,}\b", sup_text)}
    orig_blocks = {
        (s.get("id"), b.get("id")): str(b.get("text", ""))
        for s in document.get("sections", [])
        for b in s.get("blocks", [])
    }

    repaired_ops = deepcopy(operations)
    changed = False
    for op in repaired_ops:
        if not isinstance(op, dict) or op.get("op") != "replace_block" or not isinstance(op.get("text"), str):
            continue
        orig_text = orig_blocks.get((op.get("section_id"), op.get("block_id")), "")
        if not orig_text or "\n" in orig_text or orig_text.lstrip().startswith("|"):
            continue
        orig_sents = retain_guard.sentences(orig_text)
        cur_text = op["text"]
        for idx, sent in enumerate(orig_sents):
            s_dates = [m.group() for m in retain_guard.DATE.finditer(sent)]
            if not s_dates:
                continue
            if any(d.casefold() in sup_low or d.casefold() in upd_low for d in s_dates):
                continue
            body_after_date = re.sub(r"^\s*On\s+[^,]+,\s*", "", sent, flags=re.I)
            lower_pred_words = [
                w.casefold()
                for w in re.findall(r"\b[a-z][a-z0-9_-]{3,}\b", body_after_date)
                if w.casefold() not in _PAGE_UPDATE_STOPWORDS
            ]
            if not lower_pred_words:
                continue
            if any(w in sup_words for w in lower_pred_words):
                continue
            corrupted_hdr_pat = (
                re.compile(rf"\bOn\s+[^,.!\n]+,\s*{re.escape(body_after_date)}")
                if body_after_date != sent and len(body_after_date) >= 15
                else None
            )
            if corrupted_hdr_pat is not None and corrupted_hdr_pat.search(cur_text):
                cur_text = corrupted_hdr_pat.sub(lambda _: sent, cur_text, count=1)
                op["text"] = cur_text
                upd_low = f"{upd_low} {sent.casefold()}"
                changed = True
                continue
            if any(w in upd_low for w in lower_pred_words):
                continue
            # Re-insert verbatim after preceding original sentence if present, else before trailing original sentence, else append
            inserted = False
            if idx > 0 and orig_sents[idx - 1] in cur_text:
                cur_text = cur_text.replace(orig_sents[idx - 1], f"{orig_sents[idx - 1]} {sent}", 1)
                inserted = True
            elif idx + 1 < len(orig_sents) and orig_sents[-1] in cur_text:
                cur_text = cur_text.replace(orig_sents[-1], f"{sent} {orig_sents[-1]}", 1)
                inserted = True
            if not inserted:
                cur_text = f"{cur_text.rstrip()} {sent}".strip()
            op["text"] = cur_text
            upd_low = f"{upd_low} {sent.casefold()}"
            changed = True
    return repaired_ops, changed


_HANDLE_LINE_START_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?\[?(?P<hid>(?:[ofp]\d+|obs_[A-Za-z0-9_-]+|mem_[A-Za-z0-9_-]+|mm_[A-Za-z0-9_-]+))\]?\s*:\s*(?P<txt>.*)$",
    re.I,
)
_EVIDENCE_HEADING_RE = re.compile(
    r"^\s*##+\s*(?:Sources?|Evidence|Context|Supporting\s+Facts?|Facts|Observations|Memories|Mental\s+Models|Retrieved\s+Context|Documents?|Passages?)\s*:?\s*$",
    re.I,
)
_EVIDENCE_COLON_LABEL_RE = re.compile(
    r"^\s*(?:Sources?|Evidence|Context|Supporting\s+Facts?|Facts|Observations|Memories|Mental\s+Models|Retrieved\s+Context|Documents?|Passages?|Input\s+text|Text\s+to\s+(?:summarize|rewrite)|(?:Document|Passage)\s+to\s+shorten)\s*:\s*(?P<rest>.*)$",
    re.I,
)
_QUESTION_HEADING_RE = re.compile(
    r"^\s*##+\s*(?:Questions?|Tasks?|Instructions?|Answer\s+now)\b.*$",
    re.I,
)
_QUESTION_COLON_LABEL_RE = re.compile(
    r"^\s*(?:Questions?|Tasks?|Instructions?)\s*:\s*(?P<rest>.*)$",
    re.I,
)


def _clean_hindsight_unit_text(raw_t: str) -> str:
    cleaned = re.sub(r"(?:\s*\|\s*(?:When|Where|Who|Involving|Why)\s*:[^|\n]+)+\s*$", "", raw_t or "", flags=re.I).strip()
    return cleaned or (raw_t or "").strip()


def _ingest_structured_tool_payload(
    obj: Any,
    handles: dict[str, dict[str, str]],
    evidence_chunks: list[str],
) -> bool:
    """Populate `handles` and `evidence_chunks` from structured JSON tool payloads. Returns True if schema recognized."""
    if not isinstance(obj, dict):
        return False
    recognized = False
    for k in ("memories", "observations", "mental_models", "facts", "results", "items"):
        if k in obj and isinstance(obj[k], list):
            recognized = True
    for mem in obj.get("memories") or []:
        if isinstance(mem, dict):
            m_raw = str(mem.get("text") or mem.get("fact") or mem.get("content") or "")
            if m_raw:
                m_clean = _clean_hindsight_unit_text(m_raw)
                hid = str(mem.get("id") or mem.get("memory_id") or f"f{len(handles['f']) + 1}")
                handles["f"][hid] = m_clean
                evidence_chunks.append(m_clean)
    for obs in obj.get("observations") or []:
        if isinstance(obs, dict):
            o_raw = str(obs.get("text") or obs.get("observation") or obs.get("content") or "")
            if o_raw:
                o_clean = _clean_hindsight_unit_text(o_raw)
                hid = str(obs.get("id") or obs.get("observation_id") or f"o{len(handles['o']) + 1}")
                handles["o"][hid] = o_clean
                evidence_chunks.append(o_clean)
    for mm in obj.get("mental_models") or []:
        if isinstance(mm, dict):
            mtxt = str(mm.get("content") or mm.get("markdown") or mm.get("text") or "")
            if mtxt:
                hid = str(mm.get("id") or mm.get("mental_model_id") or f"p{len(handles['p']) + 1}")
                handles["p"][hid] = mtxt
                evidence_chunks.append(mtxt)
    for extra_k in ("facts", "results", "items"):
        for item in obj.get(extra_k) or []:
            if isinstance(item, dict) and item.get("text"):
                evidence_chunks.append(str(item["text"]))
            elif isinstance(item, str) and item.strip():
                evidence_chunks.append(item.strip())
    return recognized


def _extract_handles_from_lines(
    lines: list[str],
    handles: dict[str, dict[str, str]],
    evidence_chunks: list[str],
) -> tuple[bool, list[str]]:
    cur_bucket: str | None = None
    cur_hid: str | None = None
    cur_lines: list[str] = []
    pre_handle_lines: list[str] = []
    seen_any = False

    def _flush_cur() -> None:
        nonlocal cur_bucket, cur_hid, cur_lines
        if cur_bucket and cur_hid and cur_lines:
            joined_h = "\n".join(cur_lines).strip()
            if joined_h:
                handles[cur_bucket][cur_hid] = joined_h
                evidence_chunks.append(joined_h)
        cur_bucket = None
        cur_hid = None
        cur_lines = []

    for ln in lines:
        mh = _HANDLE_LINE_START_RE.match(ln)
        if mh:
            _flush_cur()
            seen_any = True
            raw_id = mh.group("hid")
            low_id = raw_id.casefold()
            bucket = "o" if low_id.startswith(("o", "obs_")) else "f" if low_id.startswith(("f", "mem_")) else "p"
            cur_bucket = bucket
            cur_hid = raw_id
            cur_lines = [mh.group("txt")]
        elif cur_hid is not None:
            if re.match(r"^\s*##\s+", ln) or _QUESTION_COLON_LABEL_RE.match(ln):
                _flush_cur()
            else:
                cur_lines.append(ln)
        elif not seen_any:
            if not re.match(r"^\s*(?:Observations|Memories|Mental\s+Models|Context|Sources?|Evidence)\s*:\s*$", ln, flags=re.I):
                pre_handle_lines.append(ln)
    _flush_cur()
    return seen_any, pre_handle_lines


def _extract_prompt_evidence_and_handles(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract retrieved handle texts (`f`, `o`, `p`), question text, and combined evidence from prompt/tool messages."""
    handles: dict[str, dict[str, str]] = {"f": {}, "o": {}, "p": {}}
    evidence_chunks: list[str] = []
    question_candidates: list[str] = []

    for msg in messages:
        m_role = str(msg.get("role", ""))
        if m_role not in ("user", "tool"):
            continue
        content = str(msg.get("content", ""))
        if not content.strip():
            continue

        # 1. Native `role == "tool"` messages (JSON payload, handle lines, or plain tool output)
        if m_role == "tool":
            json_cand = content.split("\n", 1)[1] if ("Result of " in content and "\n" in content) else content.strip()
            if json_cand.startswith("{"):
                try:
                    obj = json.loads(json_cand)
                    if _ingest_structured_tool_payload(obj, handles, evidence_chunks):
                        continue
                except ValueError:
                    pass
            seen_tool_h, _ = _extract_handles_from_lines(content.splitlines(), handles, evidence_chunks)
            if not seen_tool_h:
                stripped_tool = content.strip()
                if stripped_tool and not re.fullmatch(
                    r"(?:\[\s*\]|\{\s*\}|no\s+(?:observations|memories|facts|results)\s+found\.?)",
                    stripped_tool,
                    flags=re.I,
                ):
                    evidence_chunks.append(stripped_tool)
            continue

        # 2. Extract JSON tool payloads embedded in user messages (`Result of recall:`, raw JSON tool result, etc.)
        if "{" in content and (
            "Result of " in content
            or content.lstrip().startswith("{")
            or re.match(r"^\s*(?:Tool\s+result|Output\s+of|Result)\b[^\n]*\n\s*\{", content, flags=re.I)
        ):
            json_part = content.lstrip() if content.lstrip().startswith("{") else (content.split("\n", 1)[1] if "\n" in content else content)
            try:
                obj = json.loads(json_part)
                if _ingest_structured_tool_payload(obj, handles, evidence_chunks):
                    continue
            except ValueError:
                pass

        # 3. Extract `## Question` section if present
        m_qsec = re.search(r"##\s*Question\s*\n(.*?)(?=\n##\s+|\Z)", content, flags=re.S | re.I)
        if m_qsec:
            question_candidates.append(m_qsec.group(1).strip())

        # 4. Extract labeled handle lines (`o1: ...` including multi-line Markdown tables/continuations)
        lines = content.splitlines()
        seen_any_handle_in_msg, pre_handle_lines = _extract_handles_from_lines(lines, handles, evidence_chunks)

        if seen_any_handle_in_msg:
            if not m_qsec and not content.lstrip().startswith(("Call `done`", "## Answer now")):
                q_cand = "\n".join(pre_handle_lines).strip()
                if q_cand:
                    question_candidates.append(q_cand)
            continue

        # 5. Handleless user messages: parse explicit `Source:` / `Evidence:` / `Context:` / `## Source` envelopes
        mode: str | None = None  # "ev" | "q" | None
        ev_buf: list[str] = []
        q_buf: list[str] = []
        pre_env_q: list[str] = []
        found_explicit_ev_label = False

        def _flush_env() -> None:
            nonlocal ev_buf, q_buf
            if ev_buf:
                joined_ev = "\n".join(ev_buf).strip()
                if joined_ev:
                    evidence_chunks.append(joined_ev)
                ev_buf = []
            if q_buf:
                joined_q = "\n".join(q_buf).strip()
                if joined_q:
                    question_candidates.append(joined_q)
                q_buf = []

        for ln in lines:
            if _EVIDENCE_HEADING_RE.match(ln):
                _flush_env()
                mode = "ev"
                found_explicit_ev_label = True
                continue
            m_ec = _EVIDENCE_COLON_LABEL_RE.match(ln)
            if m_ec:
                _flush_env()
                mode = "ev"
                found_explicit_ev_label = True
                if m_ec.group("rest").strip():
                    ev_buf.append(m_ec.group("rest").strip())
                continue
            if _QUESTION_HEADING_RE.match(ln):
                _flush_env()
                mode = "q"
                continue
            m_qc = _QUESTION_COLON_LABEL_RE.match(ln)
            if m_qc:
                _flush_env()
                mode = "q"
                if m_qc.group("rest").strip():
                    q_buf.append(m_qc.group("rest").strip())
                continue
            if re.match(r"^\s*##+\s+", ln):
                _flush_env()
                mode = None
                continue
            if mode == "ev":
                ev_buf.append(ln)
            elif mode == "q":
                q_buf.append(ln)
            elif not found_explicit_ev_label:
                pre_env_q.append(ln)
        _flush_env()

        if found_explicit_ev_label and pre_env_q and not question_candidates:
            pq = "\n".join(pre_env_q).strip()
            if pq:
                question_candidates.append(pq)
        elif not found_explicit_ev_label and not m_qsec and not content.lstrip().startswith(("Call `done`", "## Answer now")):
            q_cand = "\n".join(pre_handle_lines).strip()
            if q_cand:
                question_candidates.append(q_cand)

    return {
        "handles": handles,
        "any_handles": any(bool(d) for d in handles.values()),
        "evidence_chunks": evidence_chunks,
        "question_text": question_candidates[0] if question_candidates else "",
    }


def _text_with_table_rows_expanded(stripped_text: str) -> str:
    rows, prose = _extract_markdown_table_rows(stripped_text)
    if not rows:
        return stripped_text
    row_sents = " ".join(_table_row_to_clause(r) for r in rows)
    return (prose + "\n" + row_sents).strip() if prose else row_sents


_ARITHMETIC_AGGREGATE_RE = re.compile(
    r"\b(?:total|combined|net|remaining|difference|sum|average|overall)\b|\d\s*[+\-−=]\s*\d",
    re.I,
)


def _is_arithmetic_aggregate_clause(text: str) -> bool:
    """True iff `text` expresses an arithmetic sum/difference/aggregate (never matching hyphenated IDs or unary `-5`)."""
    scrubbed = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "DATE", text or "")
    return bool(_ARITHMETIC_AGGREGATE_RE.search(scrubbed))


def _handle_supports_answer(handle_text: str, body_txt: str) -> bool:
    """Return True iff at least one proposition in `handle_text` supports a slot-compatible assertion in `body_txt`."""
    h_stripped = _strip_non_assertive_headings(handle_text or "")
    b_stripped = _strip_non_assertive_headings(body_txt or "")
    if not h_stripped or not b_stripped:
        return False

    h_exp = _text_with_table_rows_expanded(h_stripped)
    b_exp = _text_with_table_rows_expanded(b_stripped)
    h_canon = _canonicalize_claim_text(h_exp)
    b_canon = _canonicalize_claim_text(b_exp)
    h_norm = _norm_unit(h_canon)
    b_norm = _norm_unit(b_canon)
    if not h_norm or not b_norm:
        return False

    h_ids = set(re.findall(r"\b[a-z]+-\d{1,6}\b", h_norm))
    b_ids = set(re.findall(r"\b[a-z]+-\d{1,6}\b", b_norm))
    h_caps = _extract_distinctive_caps(h_canon)
    b_caps = _extract_distinctive_caps(b_canon)
    if (h_ids or h_caps) and (b_ids or b_caps):
        if not (h_ids & b_ids) and not (h_caps & b_caps):
            return False

    entity_stems = {
        _canonical_stem(tok)
        for tok in re.findall(r"[a-z0-9-]+", " ".join(h_ids | b_ids | h_caps | b_caps))
        if len(tok) > 1
    }
    is_aggregate = _is_arithmetic_aggregate_clause(b_norm)

    h_clauses, _ = _split_clauses_and_temporal_orders(h_exp)
    b_clauses, _ = _split_clauses_and_temporal_orders(b_exp)
    h_owners = _extract_ownership_map(h_exp)
    b_owners = _extract_ownership_map(b_exp)
    h_props = [_extract_clause_proposition(c, st, h_owners) for c, st in h_clauses]
    b_props = [_extract_clause_proposition(c, st, b_owners) for c, st in b_clauses]

    if not h_props or not b_props:
        h_stems = (_content_stems(h_norm) - _FRAMING_FILLER_STEMS) - entity_stems
        b_stems = (_content_stems(b_norm) - _FRAMING_FILLER_STEMS) - entity_stems
        return bool(h_stems & b_stems) if (h_stems and b_stems) else bool(_content_stems(h_norm) & _content_stems(b_norm))

    for hp in h_props:
        hp_pred_stems = (
            (hp["core_stems"] - entity_stems)
            | hp["predicates"]
            | {f"ecomp_{d}" for d, _, _, _ in hp["entity_comparatives"]}
        )
        for bp in b_props:
            # 1. Entity / identifier alignment on the clause pair
            if (hp["hyphen_ids"] or hp["caps"]) and (bp["hyphen_ids"] or bp["caps"]):
                if not (hp["hyphen_ids"] & bp["hyphen_ids"]) and not (hp["caps"] & bp["caps"]):
                    continue
            # 2. Shared non-entity predicate or attribute stem
            bp_pred_stems = (
                (bp["core_stems"] - entity_stems)
                | bp["predicates"]
                | {f"ecomp_{d}" for d, _, _, _ in bp["entity_comparatives"]}
            )
            if hp_pred_stems and bp_pred_stems:
                if not (hp["predicates"] & bp["predicates"]) and not (hp_pred_stems & bp_pred_stems):
                    continue
            elif not (hp["core_stems"] & bp["core_stems"]):
                continue
            # 3. Event-slot compatibility (reject citing another dated/located occurrence of the same entity+verb)
            if hp["pronoun_gender"] and bp["pronoun_gender"] and hp["pronoun_gender"] != bp["pronoun_gender"]:
                continue
            if hp["matrix_info"] is not None and bp["matrix_info"] is not None and not _matrix_info_matches(bp["matrix_info"], hp["matrix_info"]):
                continue
            if hp["clock_times"] and bp["clock_times"] and not (hp["clock_times"] & bp["clock_times"]):
                continue
            if hp["iso_dates"] and bp["iso_dates"] and not (hp["iso_dates"] & bp["iso_dates"]):
                continue
            if hp["month_day_dates"] and bp["month_day_dates"] and not (hp["month_day_dates"] & bp["month_day_dates"]):
                continue
            if hp["iso_dates"] and not bp["iso_dates"] and (hp["predicates"] & bp["predicates"]):
                same_pred_dated_bps = [
                    bp2 for bp2 in b_props
                    if bp2["iso_dates"]
                    and bool(hp["predicates"] & bp2["predicates"])
                    and (not hp["hyphen_ids"] or not bp2["hyphen_ids"] or bool(hp["hyphen_ids"] & bp2["hyphen_ids"]))
                    and (not hp["caps"] or not bp2["caps"] or bool(hp["caps"] & bp2["caps"]))
                ]
                if same_pred_dated_bps and not any(hp["iso_dates"] & bp2["iso_dates"] for bp2 in same_pred_dated_bps):
                    continue
            if hp["locations"] and bp["locations"] and not (hp["locations"] & bp["locations"]):
                continue
            if not is_aggregate and hp["quantities"] and bp["quantities"] and not (hp["quantities"] & bp["quantities"]):
                continue
            if hp["entity_comparatives"] and bp["entity_comparatives"] and not _entity_comparatives_match(bp["entity_comparatives"], hp["entity_comparatives"]):
                continue
            if hp["temporal_bounds"] and bp["temporal_bounds"] and not (hp["temporal_bounds"] & bp["temporal_bounds"]):
                continue
            if hp["temporal_phase"] and bp["temporal_phase"] and hp["temporal_phase"] != bp["temporal_phase"]:
                continue
            if hp["origins"] and bp["origins"] and not (hp["origins"] & bp["origins"]):
                continue
            if hp["destinations"] and bp["destinations"] and not (hp["destinations"] & bp["destinations"]):
                continue
            if (hp["predicates"] & bp["predicates"]) and hp["negated"] != bp["negated"]:
                if not (bp["status"] in ("withdrawn", "cancelled", "rejected") or hp["status"] in ("withdrawn", "cancelled", "rejected")):
                    continue
            if hp["negated"] == bp["negated"] and _check_antonym_conflict(hp["raw"], bp["raw"]) is not None:
                continue
            return True
    return False


_RETAIN_FACT_CORE_KEYS = frozenset({
    "what", "who", "when", "where", "why", "fact_kind", "fact_type",
    "occurred_start", "occurred_end", "entities", "from_attachments", "causal_relations",
})


def _canonical_retain_fact_surface_key(f: dict[str, Any]) -> tuple[Any, ...] | None:
    """Strict field-complete canonical surface key for safe automatic retain deduplication.
    Never collapses distinct directions, recipients, statuses, locations, dates, or paraphrases."""
    if not isinstance(f, dict) or f.get("causal_relations"):
        return None
    ents = tuple(sorted(_norm_unit(str(e)) for e in (f.get("entities") or [])))
    extras = tuple(
        sorted(
            (str(k), json.dumps(v, sort_keys=True, ensure_ascii=False, default=str))
            for k, v in f.items()
            if k not in _RETAIN_FACT_CORE_KEYS
        )
    )
    return (
        _norm_unit(str(f.get("what", ""))),
        _norm_unit(str(f.get("who", ""))),
        _norm_when(f.get("when")),
        _norm_unit(str(f.get("where", ""))),
        _norm_unit(str(f.get("why", ""))),
        str(f.get("fact_kind", "")).strip().casefold(),
        str(f.get("fact_type", "")).strip().casefold(),
        _norm_when(f.get("occurred_start")),
        _norm_when(f.get("occurred_end")),
        ents,
        bool(f.get("from_attachments", False)),
        extras,
    )


def _deduplicate_retain_facts(facts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Deterministically drop ONLY demonstrably identical complete retain assertions (preserving first occurrence)."""
    if len(facts) <= 1:
        return facts, False
    if any(f.get("causal_relations") for f in facts if isinstance(f, dict)):
        return facts, False
    seen_keys: set[tuple[Any, ...]] = set()
    kept: list[dict[str, Any]] = []
    changed = False
    for f in facts:
        key = _canonical_retain_fact_surface_key(f) if isinstance(f, dict) else None
        if key is None:
            kept.append(f)
            continue
        if key in seen_keys:
            changed = True
        else:
            seen_keys.add(key)
            kept.append(f)
    return kept, changed


def _has_duplicate_retain_facts(facts: list[dict[str, Any]]) -> bool:
    for i in range(len(facts)):
        fi = facts[i]
        if not isinstance(fi, dict):
            continue
        wi = str(fi.get("what", ""))
        whoi = _norm_unit(str(fi.get("who", "")))
        wheni = _norm_when(fi.get("when"))
        wherei = _norm_unit(str(fi.get("where", "")))
        whyi = _norm_unit(str(fi.get("why", "")))
        fki = str(fi.get("fact_kind", "")).strip().casefold()
        osi = _norm_when(fi.get("occurred_start"))
        oei = _norm_when(fi.get("occurred_end"))
        for j in range(i + 1, len(facts)):
            fj = facts[j]
            if not isinstance(fj, dict):
                continue
            if (
                _norm_unit(str(fj.get("who", ""))) == whoi
                and _norm_when(fj.get("when")) == wheni
                and _norm_unit(str(fj.get("where", ""))) == wherei
                and _norm_unit(str(fj.get("why", ""))) == whyi
                and str(fj.get("fact_kind", "")).strip().casefold() == fki
                and _norm_when(fj.get("occurred_start")) == osi
                and _norm_when(fj.get("occurred_end")) == oei
                and _assess_claim_equivalence(wi, str(fj.get("what", "")))["ok"]
            ):
                return True
    return False


def _audit_grounded_synthesis_against_evidence(
    *,
    role: str,
    body_txt: str,
    cited_evidence_texts: list[str],
    question_text: str,
    exhaustive_required: bool,
    all_evidence_texts: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Verify `closing_answer` / `initial_page` / `length_rewrite` body against supplied prompt evidence.
    Returns `(confirmed_violations, uncertain_issues)`."""
    confirmed: list[str] = []
    uncertain: list[str] = []
    ev_joined = "\n".join(t for t in cited_evidence_texts if t.strip()).strip()
    if not ev_joined or not body_txt.strip():
        return confirmed, uncertain

    p_stripped = _strip_non_assertive_headings(body_txt)
    e_stripped = _strip_non_assertive_headings(ev_joined)
    all_ev_stripped = _strip_non_assertive_headings(
        "\n".join(t for t in (all_evidence_texts or cited_evidence_texts) if t.strip()).strip()
    ) or e_stripped
    if not p_stripped:
        return confirmed, uncertain

    # 1. Question-target entity reachability check (catches answering about an unqueried actor when asked about another)
    if question_text:
        q_clean = re.sub(
            r"\b(?:Summarize|Answer|Cite|Explain|List|Describe|Provide|Give|Shorten|Preserve)\b",
            " ",
            question_text,
            flags=re.I,
        )
        q_ents = _extract_distinctive_caps(_canonicalize_claim_text(q_clean)) | set(
            re.findall(r"\b[a-z]+-\d{1,6}\b", q_clean.casefold())
        )
        ev_all_ents = _extract_distinctive_caps(_canonicalize_claim_text(all_ev_stripped)) | set(
            re.findall(r"\b[a-z]+-\d{1,6}\b", all_ev_stripped.casefold())
        )
        p_all_ents = _extract_distinctive_caps(_canonicalize_claim_text(p_stripped)) | set(
            re.findall(r"\b[a-z]+-\d{1,6}\b", p_stripped.casefold())
        )
        if q_ents and (q_ents <= ev_all_ents) and p_all_ents:
            reachable = set(q_ents)
            for chunk in re.split(r"(?<=[.!?])\s+|\n+", all_ev_stripped):
                c_ents = _extract_distinctive_caps(_canonicalize_claim_text(chunk)) | set(
                    re.findall(r"\b[a-z]+-\d{1,6}\b", chunk.casefold())
                )
                if c_ents & q_ents:
                    reachable |= c_ents
            if p_all_ents.isdisjoint(reachable):
                confirmed.append(f"answer_addresses_unrelated_entity(expected={sorted(q_ents)}, got={sorted(p_all_ents)})")

    # 2. Markdown table row-binding & cross-format (`table <-> prose`) conversion
    p_rows, p_prose = _extract_markdown_table_rows(p_stripped)
    e_rows, e_prose = _extract_markdown_table_rows(e_stripped)
    both_tables = bool(p_rows and e_rows)
    if both_tables:
        rem_e = list(e_rows)
        for pr in p_rows:
            idx = next((k for k, er in enumerate(rem_e) if _table_rows_equal(pr, er)), -1)
            if idx < 0:
                confirmed.append("table_row_binding_mismatch_against_evidence")
                break
            rem_e.pop(idx)
        if rem_e and not confirmed:
            if exhaustive_required:
                confirmed.append(f"omitted_supplied_table_rows({len(rem_e)})")
            else:
                p_row_tokens = {v for pr in p_rows for _, v in pr}
                for om_r in rem_e:
                    om_vals = [v for _, v in om_r]
                    if any(v in p_row_tokens for v in om_vals) and any(
                        re.search(r"\b(?:withdrawn|retracted|revoked|cancelled|canceled|rejected|refused|denied)\b", v)
                        for v in om_vals
                    ):
                        confirmed.append("omitted_conflicting_or_withdrawn_table_status_row")
                        break

    if both_tables:
        p_clause_src = p_prose
        e_clause_src = e_prose
    else:
        p_clause_src = _text_with_table_rows_expanded(p_stripped) if p_rows else p_stripped
        e_clause_src = _text_with_table_rows_expanded(e_stripped) if e_rows else e_stripped

    # 3. Temporal precedence inversion check (`before` / `after`)
    p_clauses_raw, p_orders = _split_clauses_and_temporal_orders(p_clause_src)
    e_clauses_raw, e_orders = _split_clauses_and_temporal_orders(e_clause_src)
    for earlier, later in p_orders:
        if (later, earlier) in e_orders:
            confirmed.append("temporal_order_inversion_against_evidence")
            break
    for e_ear, e_lat in e_orders:
        if (e_lat, e_ear) in p_orders and "temporal_order_inversion_against_evidence" not in confirmed:
            confirmed.append("temporal_order_inversion_against_evidence")

    p_owners = _extract_ownership_map(p_clause_src)
    e_owners = _extract_ownership_map(e_clause_src)
    p_props = [_extract_clause_proposition(c, st, p_owners) for c, st in p_clauses_raw]
    e_props = [_extract_clause_proposition(c, st, e_owners) for c, st in e_clauses_raw]

    # 4. Conditional / hedged / non-completed modality / purpose-infinitive upgrade & unsupported complex grammar
    e_cond_props = [ep for ep in e_props if ep["status"] == "conditional"]
    if e_cond_props:
        for pp in p_props:
            if pp["status"] != "conditional" and any(
                (pp["predicates"] & ep["predicates"]) or (pp["hyphen_ids"] & ep["hyphen_ids"])
                for ep in e_cond_props
            ):
                confirmed.append("conditional_permission_upgraded_to_factual")
                break

    e_hedged_props = [ep for ep in e_props if ep["status"] == "hedged"]
    if e_hedged_props:
        e_cat_props = [ep for ep in e_props if ep["status"] not in ("hedged", "conditional")]
        for pp in p_props:
            if pp["status"] == "occurred" and not pp["negated"]:
                matches_hedged = any(
                    (pp["predicates"] and (pp["predicates"] & ep["predicates"]))
                    or (
                        ((pp["hyphen_ids"] & ep["hyphen_ids"]) or (pp["caps"] & ep["caps"]))
                        and bool((pp["core_stems"] - pp["caps"] - pp["hyphen_ids"]) & (ep["core_stems"] - ep["caps"] - ep["hyphen_ids"]))
                    )
                    for ep in e_hedged_props
                )
                supported_categorically = any(
                    _proposition_entailed_by(pp, ep)
                    for ep in e_cat_props
                )
                if matches_hedged and not supported_categorically:
                    confirmed.append("hedged_claim_upgraded_to_factual")
                    break

    non_completed_statuses = (
        "capability", "obligation", "in_progress", "terminated",
        "future", "habitual", "attempt", "postponed",
    )
    e_noncomp_props = [ep for ep in e_props if ep["status"] in non_completed_statuses]
    if e_noncomp_props:
        e_completed_props = [
            ep for ep in e_props
            if ep["status"] in ("occurred", "approved", "approved_action") and not ep["negated"]
        ]
        for pp in p_props:
            if pp["status"] in ("occurred", "approved", "approved_action") and not pp["negated"]:
                matched_nc = next(
                    (
                        ep for ep in e_noncomp_props
                        if (
                            (pp["predicates"] and bool(pp["predicates"] & ep["predicates"]))
                            or (
                                ((pp["hyphen_ids"] & ep["hyphen_ids"]) or (pp["caps"] & ep["caps"]))
                                and bool(
                                    (pp["core_stems"] - pp["caps"] - pp["hyphen_ids"])
                                    & (ep["core_stems"] - ep["caps"] - ep["hyphen_ids"])
                                )
                            )
                        )
                        and (not pp["caps"] or not ep["caps"] or bool(pp["caps"] & ep["caps"]))
                        and (not pp["hyphen_ids"] or not ep["hyphen_ids"] or bool(pp["hyphen_ids"] & ep["hyphen_ids"]))
                        and (not pp["iso_dates"] or not ep["iso_dates"] or bool(pp["iso_dates"] & ep["iso_dates"]))
                        and (not pp["month_day_dates"] or not ep["month_day_dates"] or bool(pp["month_day_dates"] & ep["month_day_dates"]))
                    ),
                    None,
                )
                if matched_nc is not None and not any(_proposition_entailed_by(pp, ep2) for ep2 in e_completed_props):
                    confirmed.append(f"non_completed_modality_upgraded_to_occurred:{matched_nc['status']}")
                    break

    e_main_achieved_preds = (
        set().union(*(ep["predicates"] for ep in e_props if not ep["negated"] and ep["status"] in ("occurred", "approved", "approved_action")))
        if e_props
        else set()
    )
    e_purpose_only_preds = (set().union(*(ep["purpose_preds"] for ep in e_props)) if e_props else set()) - e_main_achieved_preds
    if e_purpose_only_preds:
        for pp in p_props:
            if pp["status"] in ("occurred", "approved", "approved_action") and not pp["negated"] and (pp["predicates"] & e_purpose_only_preds):
                confirmed.append("purpose_infinitive_upgraded_to_achieved_result")
                break

    if (
        not confirmed
        and (_has_unexpanded_complex_grammar(p_clauses_raw) or _has_unexpanded_complex_grammar(e_clauses_raw))
        and _norm_unit(_canonicalize_claim_text(p_clause_src)) != _norm_unit(_canonicalize_claim_text(e_clause_src))
    ):
        uncertain.append("unsupported_conditional_or_counterfactual_grammar")

    # 5. Directional relation conflicts (role reversal, transfer swap, endpoint swap, passive actor invention, actor/object swap)
    if not both_tables or (p_prose and e_prose):
        rel_c = _check_relation_frame_conflicts(p_clause_src, e_clause_src)
        if rel_c is not None:
            confirmed.append(f"source_relation_conflict:{rel_c}")

    # 6. Grounding of proper nouns, IDs, dates, quantities, comparators, antonyms, and JOINT single-witness slot bindings
    e_ground_src = (e_clause_src if e_rows and not p_rows else _strip_markdown_table_headers_only(e_stripped)) + (
        " " + question_text if question_text else ""
    )
    p_ground_src = p_clause_src if p_rows and not e_rows else _strip_markdown_table_headers_only(p_stripped)
    e_canon = _canonicalize_claim_text(e_ground_src)
    e_norm = _norm_unit(e_canon)
    p_canon = _canonicalize_claim_text(p_ground_src)
    p_norm = _norm_unit(p_canon)

    for cap in _extract_distinctive_caps(p_canon):
        if cap not in e_norm:
            confirmed.append(f"ungrounded_proper_noun:{cap}")
    e_ids = set(re.findall(r"\b[a-z]+-\d{1,6}\b", e_norm))
    p_ids = set(re.findall(r"\b[a-z]+-\d{1,6}\b", p_norm))
    if p_ids - e_ids:
        confirmed.append(f"ungrounded_identifier:{sorted(p_ids - e_ids)[0]}")

    e_dates = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", e_norm))
    p_dates = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", p_norm))
    if p_dates - e_dates:
        confirmed.append(f"ungrounded_date:{sorted(p_dates - e_dates)[0]}")

    e_all_mds = (
        (set().union(*(ep["month_day_dates"] for ep in e_props)) if e_props else set())
        | {d[5:] for d in e_dates if len(d) >= 10}
    )
    e_all_stems = _content_stems(e_norm)
    e_all_preds = set().union(*(ep["predicates"] | ep["purpose_preds"] for ep in e_props)) if e_props else set()
    e_all_quants = set().union(*(ep["quantities"] for ep in e_props)) if e_props else set()
    e_all_ecomps = set().union(*(ep["entity_comparatives"] for ep in e_props)) if e_props else set()
    e_all_tbounds = set().union(*(ep["temporal_bounds"] for ep in e_props)) if e_props else set()
    e_all_clocks = (
        (set().union(*(ep["clock_times"] for ep in e_props)) if e_props else set())
        | set(_extract_clause_clock_times(e_ground_src))
    )

    def _slot_inheritable_from_background(slot_key: str, val: Any, pp_obj: dict[str, Any]) -> bool:
        for bg in e_props:
            if val not in bg[slot_key]:
                continue
            if (pp_obj["hyphen_ids"] or pp_obj["caps"]) and (bg["hyphen_ids"] or bg["caps"]):
                if not (pp_obj["hyphen_ids"] & bg["hyphen_ids"]) and not (pp_obj["caps"] & bg["caps"]):
                    continue
            if pp_obj["caps"] and bg["caps"] and pp_obj["caps"] != bg["caps"]:
                continue
            bg_is_static = (not bg["predicates"]) or (bg["predicates"] <= {"store", "own", "custod", "remain"})
            if not bg_is_static and pp_obj["predicates"] and not (pp_obj["predicates"] & bg["predicates"]):
                continue
            if (pp_obj["iso_dates"] or pp_obj["month_day_dates"]) and not (bg["iso_dates"] or bg["month_day_dates"]) and not bg_is_static:
                continue
            if pp_obj["iso_dates"] and bg["iso_dates"] and not (pp_obj["iso_dates"] <= bg["iso_dates"]):
                continue
            if pp_obj["month_day_dates"] and bg["month_day_dates"] and not (pp_obj["month_day_dates"] <= bg["month_day_dates"]):
                continue
            return True
        return False

    def _witness_supports_clause(
        pp_obj: dict[str, Any],
        ep_obj: dict[str, Any],
        any_dated_in_target: bool,
        any_md_dated_in_target: bool,
        any_clock_in_target: bool,
    ) -> bool:
        if pp_obj["pronoun_gender"] and ep_obj["pronoun_gender"] and pp_obj["pronoun_gender"] != ep_obj["pronoun_gender"]:
            return False
        if pp_obj["clock_times"]:
            if ep_obj["clock_times"]:
                if not (pp_obj["clock_times"] <= ep_obj["clock_times"]):
                    return False
            elif any_clock_in_target:
                return False
        # Dates: must match witness's own date whenever target candidates carry dates
        if pp_obj["iso_dates"]:
            if ep_obj["iso_dates"]:
                if not (pp_obj["iso_dates"] <= ep_obj["iso_dates"]):
                    return False
            elif any_dated_in_target:
                return False
        if pp_obj["month_day_dates"]:
            ep_mds = set(ep_obj["month_day_dates"]) | {d[5:] for d in ep_obj["iso_dates"] if len(d) >= 10}
            if ep_mds:
                if not (pp_obj["month_day_dates"] <= ep_mds):
                    return False
            elif any_md_dated_in_target:
                return False
        # Locations, quantities, origins, destinations, comparators, temporal_bounds: must match witness OR conflict-free background
        for sk in ("locations", "quantities", "origins", "destinations", "comparators", "temporal_bounds"):
            if pp_obj[sk]:
                if ep_obj[sk]:
                    if not (pp_obj[sk] <= ep_obj[sk]):
                        return False
                else:
                    if sk == "quantities" and _is_arithmetic_aggregate_clause(pp_obj["raw"]):
                        pass
                    elif not all(_slot_inheritable_from_background(sk, v, pp_obj) for v in pp_obj[sk]):
                        return False
        # Signed / bare number binding on non-aggregate clauses (e.g. `-5` vs `5` or decimal mismatch)
        if not _is_arithmetic_aggregate_clause(pp_obj["raw"]) and pp_obj["bare_nums"] and ep_obj["bare_nums"]:
            if not (pp_obj["bare_nums"] <= ep_obj["bare_nums"]):
                return False
        # If witness specifies a comparator on the same numeric target and pp_obj drops or alters it, reject
        if ep_obj["comparators"] and not pp_obj["comparators"]:
            ep_comp_nums = {tgt.split()[0] for _, tgt in ep_obj["comparators"]}
            if pp_obj["bare_nums"] & ep_comp_nums:
                return False
        # Entity-to-entity comparatives (`A heavier than B` / `B lighter than A` / `2 kg more than`)
        if pp_obj["entity_comparatives"]:
            if not ep_obj["entity_comparatives"]:
                return False
            for p_dim, p_gt, p_lt, p_del in pp_obj["entity_comparatives"]:
                if not any(
                    p_dim == e_dim
                    and (p_del == e_del if (p_del or exhaustive_required) else True)
                    and _entities_match(p_gt, e_gt)
                    and _entities_match(p_lt, e_lt)
                    for e_dim, e_gt, e_lt, e_del in ep_obj["entity_comparatives"]
                ):
                    return False
        # Exclusive focus (`only X`, `X alone`, `solely X`): forbid ungrounded `only` AND forbid dropping `only` on witness
        if pp_obj["exclusive_focus"] or ep_obj["exclusive_focus"]:
            if not _exclusive_focus_matches(pp_obj["exclusive_focus"], ep_obj["exclusive_focus"]):
                return False
        # Temporal phase (`previously/formerly` vs `currently/now` or unmarked present)
        if (pp_obj["temporal_phase"] == "past_prior") != (ep_obj["temporal_phase"] == "past_prior"):
            return False
        if pp_obj["temporal_phase"] and ep_obj["temporal_phase"] and pp_obj["temporal_phase"] != ep_obj["temporal_phase"]:
            return False
        # Matrix reporting scope (`X said that ...` vs `X did not say that ...` vs `X confirmed that ...`)
        if pp_obj["matrix_info"] is not None or ep_obj["matrix_info"] is not None:
            if not _matrix_info_matches(pp_obj["matrix_info"], ep_obj["matrix_info"]):
                return False
        # Transfers (`sender/recipient/theme`)
        if pp_obj["transfers"] and ep_obj["transfers"]:
            if not _transfers_match(pp_obj["transfers"], ep_obj["transfers"]):
                return False
        # Relation frames on witness (enforces per-witness possessor/object binding across multi-event sources)
        caps_stems_pair = frozenset(_canonical_stem(c) for c in (pp_obj["caps"] | ep_obj["caps"]))
        p_w_frames = [(v, a, b) for v, a, b in pp_obj["frames"] if b != frozenset({("__clause__",)})]
        e_w_frames = [(v, a, b) for v, a, b in ep_obj["frames"] if b != frozenset({("__clause__",)})]
        if p_w_frames and e_w_frames:
            for pv, pa, pb in p_w_frames:
                same_v = [(ea, eb) for ev, ea, eb in e_w_frames if ev == pv]
                if same_v and not any(
                    ((ea == _UNSPEC_ENTITY and pa == _UNSPEC_ENTITY) or _entities_match(pa, ea))
                    and _entities_match(pb, eb, caps_stems_pair)
                    for ea, eb in same_v
                ):
                    return False
        # Antonym / opposite state conflict on matching polarity
        if pp_obj["negated"] == ep_obj["negated"] and _check_antonym_conflict(pp_obj["raw"], ep_obj["raw"]) is not None:
            return False
        # Polarity & epistemic status on matching scope
        scope_matches = (
            (pp_obj["caps"] <= ep_obj["caps"] or not pp_obj["caps"] or not ep_obj["caps"])
            and (pp_obj["hyphen_ids"] <= ep_obj["hyphen_ids"] or not pp_obj["hyphen_ids"] or not ep_obj["hyphen_ids"])
            and (pp_obj["predicates"] <= ep_obj["predicates"] or not pp_obj["predicates"] or not ep_obj["predicates"])
        )
        if scope_matches:
            if pp_obj["negated"] != ep_obj["negated"]:
                return False
            if pp_obj["status"] != ep_obj["status"]:
                if not ({pp_obj["status"], ep_obj["status"]} <= {"occurred", "approved", "approved_action"}):
                    return False
        return True

    for pp in p_props:
        ungrounded_preds = pp["predicates"] - (e_all_preds | e_all_stems)
        if ungrounded_preds:
            confirmed.append(f"ungrounded_action_predicate:{sorted(ungrounded_preds)[0]}")
            continue
        if pp["month_day_dates"] and not (pp["month_day_dates"] <= e_all_mds):
            confirmed.append(f"ungrounded_month_day_date:{sorted(pp['month_day_dates'] - e_all_mds)[0]}")
            continue
        if pp["clock_times"] and not (pp["clock_times"] <= e_all_clocks):
            confirmed.append(f"ungrounded_clock_time_or_timezone:{sorted(pp['clock_times'] - e_all_clocks)[0]}")
            continue
        if pp["quantities"] and not (pp["quantities"] <= e_all_quants):
            if not _is_arithmetic_aggregate_clause(pp["raw"]):
                confirmed.append(f"ungrounded_quantity_binding:{sorted(pp['quantities'] - e_all_quants)[0]}")
                continue
        if pp["comparators"]:
            e_all_comps = set().union(*(ep["comparators"] for ep in e_props)) if e_props else set()
            if not (pp["comparators"] <= e_all_comps):
                confirmed.append("comparator_direction_or_threshold_mismatch")
                continue
        if pp["entity_comparatives"]:
            if not e_all_ecomps or not all(
                any(
                    p_dim == e_dim
                    and (p_del == e_del if (p_del or exhaustive_required) else True)
                    and _entities_match(p_gt, e_gt)
                    and _entities_match(p_lt, e_lt)
                    for e_dim, e_gt, e_lt, e_del in e_all_ecomps
                )
                for p_dim, p_gt, p_lt, p_del in pp["entity_comparatives"]
            ):
                confirmed.append("entity_comparative_direction_or_delta_mismatch")
                continue
        if pp["temporal_bounds"] and not (pp["temporal_bounds"] <= e_all_tbounds):
            confirmed.append("temporal_bound_direction_or_target_mismatch")
            continue

        # Antonym conflict against all topic-matching evidence propositions
        topic_es = [
            ep for ep in e_props
            if (pp["hyphen_ids"] and (pp["hyphen_ids"] & ep["hyphen_ids"]))
            or (pp["caps"] and (pp["caps"] & ep["caps"]))
            or (not pp["hyphen_ids"] and not pp["caps"] and bool(pp["core_stems"] & ep["core_stems"]))
        ]
        if topic_es:
            ant_conflicts = [
                _check_antonym_conflict(pp["raw"], ep["raw"])
                for ep in topic_es
                if pp["negated"] == ep["negated"]
            ]
            if ant_conflicts and all(c is not None for c in ant_conflicts) and not any(
                pp["negated"] != ep["negated"] and _check_antonym_conflict(pp["raw"], ep["raw"]) is not None
                for ep in topic_es
            ):
                confirmed.append(f"antonym_state_conflict:{ant_conflicts[0]}")
                continue

        # Joint single-witness event-slot check (including no-frame copular/attribute/possessive clauses)
        if e_props and (
            pp["frames"]
            or pp["clock_times"]
            or pp["pronoun_gender"]
            or pp["iso_dates"]
            or pp["month_day_dates"]
            or pp["locations"]
            or pp["quantities"]
            or pp["bare_nums"]
            or pp["origins"]
            or pp["destinations"]
            or pp["comparators"]
            or pp["entity_comparatives"]
            or pp["exclusive_focus"]
            or pp["temporal_bounds"]
            or pp["temporal_phase"]
            or pp["matrix_info"] is not None
            or pp["status"] != "occurred"
            or pp["negated"]
            or any(
                ep["negated"]
                or ep["status"] != "occurred"
                or bool(ep["exclusive_focus"])
                or bool(ep["temporal_phase"])
                or bool(ep["pronoun_gender"])
                or bool(ep["clock_times"])
                for ep in topic_es
            )
            or (len(e_props) > 1 and bool(pp["caps"] | pp["hyphen_ids"]))
        ):
            non_ent_pp_stems = pp["core_stems"] - pp["caps"] - pp["hyphen_ids"] - set(pp["iso_dates"])
            pp_ecomp_dims = {d for d, _, _, _ in pp["entity_comparatives"]}
            cand_es = [
                ep for ep in e_props
                if (pp["predicates"] and (pp["predicates"] & ep["predicates"]))
                or (pp_ecomp_dims and bool(pp_ecomp_dims & {d for d, _, _, _ in ep["entity_comparatives"]}))
                or (
                    not pp["predicates"]
                    and (
                        ((pp["hyphen_ids"] & ep["hyphen_ids"]) or (pp["caps"] & ep["caps"]))
                        and (not non_ent_pp_stems or bool(non_ent_pp_stems & (ep["core_stems"] - ep["caps"] - ep["hyphen_ids"])))
                    )
                )
                or (not pp["predicates"] and not pp["hyphen_ids"] and not pp["caps"] and bool(pp["core_stems"] & ep["core_stems"]))
            ]
            if not cand_es and not pp["predicates"] and non_ent_pp_stems and topic_es:
                # Entity exists in evidence, but its non-entity attribute/predicate stems came from a different entity's clause
                if non_ent_pp_stems <= e_all_stems:
                    confirmed.append("cross_entity_attribute_or_possessor_recombination")
                    continue
            if cand_es:
                same_ent_es = [
                    ep for ep in cand_es
                    if (not pp["caps"] or not ep["caps"] or pp["caps"] <= ep["caps"])
                    and (not pp["hyphen_ids"] or not ep["hyphen_ids"] or bool(pp["hyphen_ids"] & ep["hyphen_ids"]))
                ]
                if not same_ent_es and (pp["predicates"] or non_ent_pp_stems):
                    confirmed.append("event_actor_or_object_recombination")
                    continue
                target_es = same_ent_es or cand_es
                any_dated_target = any(bool(ep["iso_dates"]) for ep in target_es)
                any_md_dated_target = any(bool(ep["month_day_dates"] or ep["iso_dates"]) for ep in target_es)
                any_clock_target = any(bool(ep["clock_times"]) for ep in target_es)
                if not any(_witness_supports_clause(pp, ep, any_dated_target, any_md_dated_target, any_clock_target) for ep in target_es):
                    confirmed.append("event_slot_witness_recombination_or_mismatch")
                    continue

    # 7. Exhaustive summary / rewrite completeness check
    assertive_e_props = [ep for ep in e_props if ep["frames"] or _clause_has_verbal_predicate(ep["raw"])]
    if exhaustive_required and assertive_e_props and not confirmed:
        all_e_ids = set().union(*(ep["hyphen_ids"] for ep in assertive_e_props))
        shared_tid = next(iter(all_e_ids)) if len(all_e_ids) == 1 and next(iter(all_e_ids)) in p_norm else None
        missing_eps = [
            ep for ep in assertive_e_props
            if not any(_proposition_entailed_by(pp, ep, shared_single_topic_id=shared_tid) for pp in p_props)
            and not (
                ep["core_stems"]
                and not ep["negated"]
                and ep["status"] == "occurred"
                and not ep["exclusive_focus"]
                and not ep["comparators"]
                and not ep["entity_comparatives"]
                and not ep["temporal_bounds"]
                and not ep["temporal_phase"]
                and len(ep["core_stems"] & _content_stems(p_norm)) / len(ep["core_stems"]) >= 0.80
                and not (ep["predicates"] - set().union(*(pp["predicates"] for pp in p_props)) if p_props else ep["predicates"])
            )
        ]
        if missing_eps:
            if role == "length_rewrite":
                confirmed.append(f"length_rewrite_omitted_source_claims({len(missing_eps)})")
            else:
                uncertain.append(f"exhaustive_summary_omitted_supplied_event({missing_eps[0]['raw']!r})")

    return list(dict.fromkeys(confirmed)), list(dict.fromkeys(uncertain))


def runtime_critic_check(
    role: str,
    messages: list[dict[str, Any]],
    response_schema: dict[str, Any] | None,
    raw_output: str,
    document: dict[str, Any] | None = None,
    source_chunk: str | None = None,
    event_date: str | None = None,
) -> dict[str, Any]:
    """Prompt-only runtime verification & deterministic repair (used by Gateway at inference).

    Implements the Two-Tier Gateway Verification Contract:
      - `confirmed_violations`: high-confidence contract/fidelity violations that MUST NOT
        be auto-persisted if unresolved after 1-shot Critic Retry.
      - `uncertain_issues`: heuristic or partial-grammar review signals that trigger 1-shot
        Critic Retry when budget permits, but return `verification_status="uncertain_review"`
        (preserving mixed facts without destructive deletion) if no confirmed violations exist.
    """
    thinking, answer, malformed_think = split_thinking_and_answer(raw_output)
    confirmed_violations: list[str] = []
    uncertain_issues: list[str] = []
    repairs_applied: list[str] = []

    if malformed_think:
        return {
            "ok": False,
            "verification_status": "rejected_confirmed_violation",
            "repaired_answer": answer,
            "thinking": thinking,
            "confirmed_violations": ["unclosed_think_tag"],
            "uncertain_issues": [],
            "repairs_applied": [],
            "issues": ["unclosed_think_tag"],
            "critic_feedback": "Close your <think> block concisely with </think> and emit only the required response.",
        }

    user_prompt = messages[-1]["content"] if messages else ""
    if user_prompt and answer:
        cand_answer = repair_prompt_grounded_proper_nouns(user_prompt, answer)
        if cand_answer != answer:
            if response_schema is None:
                answer = cand_answer
                repairs_applied.append("proper_noun_typo_repair")
            else:
                try:
                    strict_json_loads(cand_answer)
                    answer = cand_answer
                    repairs_applied.append("proper_noun_typo_repair")
                except ValueError:
                    pass
    if has_instruction_leak(user_prompt, answer):
        confirmed_violations.append("prompt_instruction_copied_into_output")

    if role == "query_rewrite":
        words = answer.split()
        if len(words) == 0 or answer.startswith("{") or len(words) > 40:
            confirmed_violations.append(f"query_rewrite_invalid_length_{len(words)}")
        elif len(words) > 12:
            uncertain_issues.append(f"query_rewrite_soft_length_{len(words)}")
        all_issues = confirmed_violations + uncertain_issues
        status = (
            "rejected_confirmed_violation"
            if confirmed_violations
            else "uncertain_review"
            if uncertain_issues
            else "passed_checks"
        )
        return {
            "ok": not all_issues,
            "verification_status": status,
            "repaired_answer": answer,
            "thinking": thinking,
            "confirmed_violations": confirmed_violations,
            "uncertain_issues": uncertain_issues,
            "repairs_applied": repairs_applied,
            "issues": all_issues,
            "critic_feedback": (
                "Output a concise plain-text search query of 5 to 10 words (strictly <= 12 words), with no JSON or punctuation wrapper."
                if all_issues else None
            ),
        }

    if response_schema is not None:
        # Apply deterministic delta postcheck first when document is known
        if role in ("retraction", "page_update") and document is not None:
            repaired_json, audit = native_postcheck.postcheck(document, answer)
            if repaired_json is not None and repaired_json != answer:
                answer = repaired_json
                repairs_applied.append("native_postcheck_delta_repair")
            elif repaired_json is not None:
                answer = repaired_json
        try:
            parsed = strict_json_loads(answer)
            Draft202012Validator(response_schema).validate(parsed)
        except (ValueError, ValidationError) as exc:
            err = f"schema_error:{exc}"
            return {
                "ok": False,
                "verification_status": "rejected_schema",
                "repaired_answer": answer,
                "thinking": thinking,
                "confirmed_violations": [err],
                "uncertain_issues": [],
                "repairs_applied": repairs_applied,
                "issues": [err],
                "critic_feedback": f"Your JSON failed schema validation ({exc}). Emit strictly valid JSON matching the schema.",
            }

        if role == "followup_call":
            q = " ".join(str(parsed.get("query", "")).split())
            prior_empty = extract_prior_empty_queries(messages)
            if q.casefold() in prior_empty:
                broadened = broaden_repeated_followup_query(messages, q, prior_empty)
                if broadened != q and broadened.casefold() not in prior_empty:
                    parsed["query"] = broadened
                    q = broadened
                    answer = json.dumps(parsed, ensure_ascii=False)
                    repairs_applied.append("followup_broaden_query_repair")
                else:
                    confirmed_violations.append(f"followup_repeats_prior_empty_query({q!r})")
            q_words = q.split()
            if len(q_words) == 0 or len(q_words) > 40:
                confirmed_violations.append(f"followup_query_word_count_{len(q_words)}")
            elif len(q_words) > 12:
                uncertain_issues.append(f"followup_query_soft_word_count_{len(q_words)}")

        elif role == "reflect_tool_call":
            call_obj = parsed.get("call") if isinstance(parsed, dict) else None
            if not isinstance(call_obj, dict):
                confirmed_violations.append("reflect_tool_call_missing_call_object")
            else:
                t_name = str(call_obj.get("name", ""))
                t_args = call_obj.get("arguments")
                if not isinstance(t_args, dict):
                    confirmed_violations.append("reflect_tool_call_invalid_arguments")
                elif t_name in ("recall", "search_observations", "search_mental_models"):
                    q = " ".join(str(t_args.get("query", "")).split())
                    prior_empty = extract_prior_empty_queries(messages)
                    if q.casefold() in prior_empty:
                        broadened = broaden_repeated_followup_query(messages, q, prior_empty)
                        if broadened != q and broadened.casefold() not in prior_empty:
                            t_args["query"] = broadened
                            q = broadened
                            answer = json.dumps(parsed, ensure_ascii=False)
                            repairs_applied.append("followup_broaden_query_repair")
                        else:
                            confirmed_violations.append(f"followup_repeats_prior_empty_query({q!r})")
                    q_words = q.split()
                    if len(q_words) == 0 or len(q_words) > 40:
                        confirmed_violations.append(f"followup_query_word_count_{len(q_words)}")
                    elif len(q_words) > 12:
                        uncertain_issues.append(f"followup_query_soft_word_count_{len(q_words)}")
                elif t_name == "done":
                    body_key = "markdown" if "markdown" in t_args else "answer"
                    body_txt = str(t_args.get(body_key, ""))
                    if body_txt:
                        msg_sources = [str(m.get("content", "")) for m in messages if m.get("role") != "system"] or [user_prompt]
                        clk_viols = retain_guard.date_only_clock_violations(body_txt, msg_sources)
                        if clk_viols:
                            confirmed_violations.append(
                                f"unsupported_clock_time_for_date({clk_viols[0]['date']}@{clk_viols[0]['clock']})"
                            )
                        if t_args.get("answer_found") is True:
                            ev_info = _extract_prompt_evidence_and_handles(messages)
                            cited_texts: list[str] = []
                            for ck, pfx in (("memory_ids", "f"), ("observation_ids", "o"), ("mental_model_ids", "p")):
                                cids = t_args.get(ck) or []
                                if len(cids) != len(set(cids)):
                                    confirmed_violations.append(f"duplicate_citations:{ck}")
                                for hid in cids:
                                    if ev_info["any_handles"] and hid not in ev_info["handles"][pfx]:
                                        confirmed_violations.append(f"unknown_cited_handle:{hid}")
                                    elif hid in ev_info["handles"][pfx]:
                                        htxt = ev_info["handles"][pfx][hid]
                                        cited_texts.append(htxt)
                                        if not _handle_supports_answer(htxt, body_txt):
                                            confirmed_violations.append(f"unrelated_cited_handle:{hid}")
                            if cited_texts or ev_info["evidence_chunks"]:
                                c_v, u_v = _audit_grounded_synthesis_against_evidence(
                                    role="closing_answer",
                                    body_txt=body_txt,
                                    cited_evidence_texts=cited_texts or ev_info["evidence_chunks"],
                                    question_text=ev_info["question_text"],
                                    exhaustive_required=bool(
                                        re.search(r"\b(?:summarize\s+all|all\s+supplied\s+facts|every\s+event)\b", user_prompt, re.I)
                                    ),
                                    all_evidence_texts=ev_info["evidence_chunks"],
                                )
                                confirmed_violations.extend(c_v)
                                uncertain_issues.extend(u_v)
                            else:
                                uncertain_issues.append("unrecognized_or_missing_source_evidence_envelope")

        elif role in ("retraction", "page_update") and document is None:
            uncertain_issues.append("unrecognized_or_missing_prior_document_envelope")

        elif role in ("retraction", "page_update") and document is not None:
            updated_doc, op_errors = apply_delta_operations_strict(document, parsed.get("operations", []))
            confirmed_violations.extend(op_errors)
            if role == "retraction" and updated_doc is not None and not op_errors and user_prompt:
                # Stock Hindsight 1.2.1 discards `spark_verification` and prunes retracted grounding on HTTP 200;
                # lingering retracted facts and destructive over-deletions are confirmed violations -> HTTP 422 if unresolved,
                # while surviving claims rewritten with uncertain equivalence emit `uncertain_issues` -> HTTP 200 + ledger.
                confirmed_violations.extend(_find_lingering_retracted_facts(user_prompt, updated_doc, original_doc=document))
                c_ret, u_ret = _audit_retraction_preservation(user_prompt, document, updated_doc)
                confirmed_violations.extend(c_ret)
                uncertain_issues.extend(u_ret)
            if role == "page_update" and updated_doc is not None and not op_errors and user_prompt:
                doc_text = " ".join(
                    b.get("text", "") for s in document.get("sections", []) for b in s.get("blocks", [])
                )
                src_pool = [doc_text, user_prompt]
                if parsed.get("operations"):
                    restored_ops, restored_any = _restore_unrelated_dropped_dated_sentences(
                        document, parsed.get("operations", []), user_prompt
                    )
                    if restored_any:
                        cand_restored = dict(parsed, operations=restored_ops)
                        cand_rdoc, cand_rerrs = apply_delta_operations_strict(document, restored_ops)
                        if cand_rdoc is not None and not cand_rerrs:
                            try:
                                Draft202012Validator(response_schema).validate(cand_restored)
                                parsed = cand_restored
                                updated_doc = cand_rdoc
                                answer = json.dumps(parsed, ensure_ascii=False)
                                if "native_postcheck_delta_repair" not in repairs_applied:
                                    repairs_applied.append("native_postcheck_delta_repair")
                                if "page_update_preserve_unrelated_dated_sentence" not in repairs_applied:
                                    repairs_applied.append("page_update_preserve_unrelated_dated_sentence")
                            except ValidationError:
                                pass
                repaired_ops = deepcopy(parsed.get("operations", []))
                stripped_any = False
                for op in repaired_ops:
                    if isinstance(op, dict):
                        if isinstance(op.get("text"), str):
                            new_t, sv = retain_guard.strip_unsupported_date_only_clocks(op["text"], src_pool)
                            if sv and new_t != op["text"]:
                                op["text"] = new_t
                                stripped_any = True
                        if isinstance(op.get("blocks"), list):
                            for bi, blk in enumerate(op["blocks"]):
                                if isinstance(blk, str):
                                    new_t, sv = retain_guard.strip_unsupported_date_only_clocks(blk, src_pool)
                                    if sv and new_t != blk:
                                        op["blocks"][bi] = new_t
                                        stripped_any = True
                                elif isinstance(blk, dict) and isinstance(blk.get("text"), str):
                                    new_t, sv = retain_guard.strip_unsupported_date_only_clocks(blk["text"], src_pool)
                                    if sv and new_t != blk["text"]:
                                        blk["text"] = new_t
                                        stripped_any = True
                if stripped_any:
                    cand_parsed = dict(parsed, operations=repaired_ops)
                    cand_doc, cand_errs = apply_delta_operations_strict(document, repaired_ops)
                    if cand_doc is not None and not cand_errs:
                        try:
                            Draft202012Validator(response_schema).validate(cand_parsed)
                            parsed = cand_parsed
                            updated_doc = cand_doc
                            answer = json.dumps(parsed, ensure_ascii=False)
                            if "retain_guard_fact_repair" not in repairs_applied:
                                repairs_applied.append("retain_guard_fact_repair")
                        except ValidationError:
                            pass
                upd_text = " ".join(
                    b.get("text", "") for s in updated_doc.get("sections", []) for b in s.get("blocks", [])
                )
                uncertain_issues.extend(_find_unintegrated_supporting_facts(user_prompt, upd_text, updated_doc))
                clk_viols = retain_guard.date_only_clock_violations(upd_text, src_pool)
                if clk_viols:
                    v0 = clk_viols[0]
                    hint = (
                        f"keep {v0['date']} strictly date-only with NO clock time"
                        if not v0["allowed_clocks"]
                        else f"allowed={','.join(v0['allowed_clocks'])}"
                    )
                    confirmed_violations.append(
                        f"unsupported_clock_time_for_date({v0['date']}@{v0['clock']} — {hint})"
                    )

        elif role == "consolidation":
            cleared_unrel = False
            for f in parsed.get("facts", []):
                for edge in f.get("existing", []):
                    if edge.get("effect") == "unrelated" and "observation_text" in edge and edge["observation_text"]:
                        edge["observation_text"] = ""
                        cleared_unrel = True
            if cleared_unrel:
                cand_json = json.dumps(parsed, ensure_ascii=False)
                try:
                    if response_schema is not None:
                        Draft202012Validator(response_schema).validate(parsed)
                    answer = cand_json
                    repairs_applied.append("consolidation_clear_unrelated_obs_text")
                except ValidationError:
                    confirmed_violations.append("unrelated_edge_has_observation_text")

            del_ids = _extract_consolidation_delete_ids(parsed)
            if del_ids:
                prompt_obs_ids = set(
                    re.findall(r"\b(?:obs_[A-Za-z0-9_-]+|[A-Za-z0-9_-]+-o\d+|O\d+)\b", user_prompt)
                )
                has_retract_cue = bool(
                    re.search(
                        r"\b(?:retract|retracted|withdraw|withdrawn|void|voided|obsolete|superseded|delete|duplicate)\b",
                        user_prompt,
                        re.I,
                    )
                )
                for oid in sorted(del_ids):
                    if prompt_obs_ids and oid not in prompt_obs_ids:
                        confirmed_violations.append(f"consolidation_delete_unknown_id:{oid}")
                    elif not has_retract_cue:
                        confirmed_violations.append(f"consolidation_unrequested_delete:{oid}")
                    else:
                        uncertain_issues.append(f"consolidation_delete_requires_review:{oid}")

            if user_prompt:
                cand_parsed = deepcopy(parsed)
                stripped_cons = False
                for f in cand_parsed.get("facts", []):
                    new_list = f.get("new")
                    if isinstance(new_list, list):
                        for ni, item in enumerate(new_list):
                            if isinstance(item, str):
                                new_t, sv = retain_guard.strip_unsupported_date_only_clocks(item, [user_prompt])
                                if sv and new_t != item:
                                    new_list[ni] = new_t
                                    stripped_cons = True
                    for edge in f.get("existing", []):
                        if isinstance(edge, dict) and isinstance(edge.get("text"), str) and edge["text"]:
                            new_t, sv = retain_guard.strip_unsupported_date_only_clocks(edge["text"], [user_prompt])
                            if sv and new_t != edge["text"]:
                                edge["text"] = new_t
                                stripped_cons = True
                if stripped_cons:
                    try:
                        Draft202012Validator(response_schema).validate(cand_parsed)
                        parsed = cand_parsed
                        answer = json.dumps(parsed, ensure_ascii=False)
                        if "retain_guard_fact_repair" not in repairs_applied:
                            repairs_applied.append("retain_guard_fact_repair")
                    except ValidationError:
                        pass
                cons_texts = [
                    str(x) for f in parsed.get("facts", []) for x in f.get("new", [])
                ] + [
                    str(e.get("text", "")) for f in parsed.get("facts", []) for e in f.get("existing", []) if e.get("text")
                ]
                clk_viols = retain_guard.date_only_clock_violations("\n".join(cons_texts), [user_prompt])
                if clk_viols:
                    v0 = clk_viols[0]
                    hint = (
                        f"keep {v0['date']} strictly date-only with NO clock time"
                        if not v0["allowed_clocks"]
                        else f"allowed={','.join(v0['allowed_clocks'])}"
                    )
                    confirmed_violations.append(
                        f"unsupported_clock_time_for_date({v0['date']}@{v0['clock']} — {hint})"
                    )

        elif role == "retain":
            eff_chunk = (source_chunk or "").strip()
            if not eff_chunk and user_prompt:
                for marker in ("\nContent:\n", "Content:\n", "Text to extract facts from:", "INPUT TEXT:", "Source:", "Chunk:"):
                    if marker in user_prompt:
                        eff_chunk = user_prompt.split(marker, 1)[1].strip()
                        break
            if not eff_chunk:
                ev_ret = _extract_prompt_evidence_and_handles(messages)
                if ev_ret["evidence_chunks"]:
                    eff_chunk = "\n".join(ev_ret["evidence_chunks"]).strip()
            facts_list = parsed.get("facts", [])
            if not eff_chunk:
                if facts_list:
                    uncertain_issues.append("unrecognized_or_missing_retain_source_envelope")
            else:
                deduped_facts, did_dedup = _deduplicate_retain_facts(facts_list)
                if did_dedup:
                    cand_dedup = dict(parsed, facts=deduped_facts)
                    try:
                        Draft202012Validator(response_schema).validate(cand_dedup)
                        parsed = cand_dedup
                        facts_list = deduped_facts
                        answer = json.dumps(parsed, ensure_ascii=False)
                        repairs_applied.append("retain_dedup_duplicate_facts")
                    except ValidationError:
                        confirmed_violations.append("retain_duplicate_extracted_fact")
                seen_exact_retain: set[tuple[Any, ...]] = set()
                has_exact_dup = False
                for rf in facts_list:
                    if isinstance(rf, dict):
                        rk = _canonical_retain_fact_surface_key({k: v for k, v in rf.items() if k != "causal_relations"})
                        if rk is not None:
                            if rk in seen_exact_retain:
                                has_exact_dup = True
                                break
                            seen_exact_retain.add(rk)
                if has_exact_dup:
                    confirmed_violations.append("retain_duplicate_extracted_fact")
                elif _has_duplicate_retain_facts(facts_list):
                    uncertain_issues.append("retain_possible_semantic_duplicate_fact")
                if not facts_list and len(eff_chunk.split()) >= 5 and not retain_guard.NONASSERTED.search(eff_chunk):
                    confirmed_violations.append("retain_empty_facts_on_nonempty_chunk")
                if event_date:
                    repaired_facts = []
                    repaired_any = False
                    for fact in facts_list:
                        prop = retain_guard.propose_fact_repair(fact, eff_chunk, event_date)
                        if prop["changes"]:
                            repaired_facts.append(prop["fact"])
                            repaired_any = True
                            if "retain_guard_fact_repair" not in repairs_applied:
                                repairs_applied.append("retain_guard_fact_repair")
                        else:
                            if prop["audit"]["issues"]:
                                confirmed_violations.append(
                                    f"retain_guard_confirmed:{prop['audit']['issues'][0]['kind']}"
                                )
                            elif prop["audit"]["uncertain"]:
                                uncertain_issues.append(
                                    f"retain_guard_uncertain:{prop['audit']['uncertain'][0]}"
                                )
                            repaired_facts.append(fact)
                    if repaired_any:
                        parsed["facts"] = repaired_facts
                        answer = json.dumps(parsed, ensure_ascii=False)
                omitted_ents = _find_omitted_retain_entities(eff_chunk, answer)
                if omitted_ents:
                    uncertain_issues.append(
                        "retain_omitted_distinct_entities("
                        + ", ".join(omitted_ents)
                        + " — deduplicate only identical statements and extract each distinct actor/statement)"
                    )

        elif role in ("closing_answer", "initial_page"):
            body_key = "markdown" if role == "initial_page" else "answer"
            body_txt = str(parsed.get(body_key, ""))
            ev_info = _extract_prompt_evidence_and_handles(messages)
            cited_texts = []
            for ck, pfx in (("memory_ids", "f"), ("observation_ids", "o"), ("mental_model_ids", "p")):
                cids = parsed.get(ck) or []
                if len(cids) != len(set(cids)):
                    confirmed_violations.append(f"duplicate_citations:{ck}")
                if parsed.get("answer_found") is False and cids:
                    confirmed_violations.append(f"citations_on_abstention:{ck}")
                for hid in cids:
                    if ev_info["any_handles"] and hid not in ev_info["handles"][pfx]:
                        confirmed_violations.append(f"unknown_cited_handle:{hid}")
                    elif hid in ev_info["handles"][pfx]:
                        htxt = ev_info["handles"][pfx][hid]
                        cited_texts.append(htxt)
                        if parsed.get("answer_found") is True and body_txt and not _handle_supports_answer(htxt, body_txt):
                            confirmed_violations.append(f"unrelated_cited_handle:{hid}")
            if body_txt:
                msg_sources = [str(m.get("content", "")) for m in messages if m.get("role") != "system"] or [user_prompt]
                new_body, sv = retain_guard.strip_unsupported_date_only_clocks(body_txt, msg_sources)
                if sv and new_body != body_txt:
                    cand_parsed = dict(parsed, **{body_key: new_body})
                    try:
                        Draft202012Validator(response_schema).validate(cand_parsed)
                        parsed = cand_parsed
                        body_txt = new_body
                        answer = json.dumps(parsed, ensure_ascii=False)
                        if "retain_guard_fact_repair" not in repairs_applied:
                            repairs_applied.append("retain_guard_fact_repair")
                    except ValidationError:
                        pass
                clk_viols = retain_guard.date_only_clock_violations(body_txt, msg_sources)
                if clk_viols:
                    confirmed_violations.append(
                        f"unsupported_clock_time_for_date({clk_viols[0]['date']}@{clk_viols[0]['clock']})"
                    )
                if parsed.get("answer_found") is not False:
                    if cited_texts or ev_info["evidence_chunks"]:
                        exhaustive_req = bool(
                            re.search(r"\b(?:summarize\s+all|all\s+supplied\s+facts|every\s+event)\b", user_prompt, re.I)
                        )
                        c_v, u_v = _audit_grounded_synthesis_against_evidence(
                            role=role,
                            body_txt=body_txt,
                            cited_evidence_texts=cited_texts or ev_info["evidence_chunks"],
                            question_text=ev_info["question_text"],
                            exhaustive_required=exhaustive_req,
                            all_evidence_texts=ev_info["evidence_chunks"],
                        )
                        confirmed_violations.extend(c_v)
                        uncertain_issues.extend(u_v)
                    else:
                        uncertain_issues.append("unrecognized_or_missing_source_evidence_envelope")
    elif role == "length_rewrite" and messages and answer:
        msg_sources = [str(m.get("content", "")) for m in messages if m.get("role") != "system"]
        new_ans, sv = retain_guard.strip_unsupported_date_only_clocks(answer, msg_sources)
        if sv and new_ans != answer:
            answer = new_ans
            if "retain_guard_fact_repair" not in repairs_applied:
                repairs_applied.append("retain_guard_fact_repair")
        clk_viols = retain_guard.date_only_clock_violations(answer, msg_sources)
        if clk_viols:
            confirmed_violations.append(
                f"unsupported_clock_time_for_date({clk_viols[0]['date']}@{clk_viols[0]['clock']})"
            )
        src_body = ""
        for marker in ("Text to rewrite:", "Document to shorten:", "Passage to shorten:", "Input text:"):
            if marker in user_prompt:
                src_body = user_prompt.split(marker, 1)[1].strip()
                src_body = re.split(r"\n\s*(?:Observations|Memories|Mental\s+Models|Context)\s*:\s*\n", src_body, maxsplit=1, flags=re.I)[0].strip()
                break
        if not src_body:
            ev_lr = _extract_prompt_evidence_and_handles(messages)
            if ev_lr["evidence_chunks"]:
                src_body = "\n".join(ev_lr["evidence_chunks"]).strip()
        if src_body:
            c_v, u_v = _audit_grounded_synthesis_against_evidence(
                role="length_rewrite",
                body_txt=answer,
                cited_evidence_texts=[src_body],
                question_text="",
                exhaustive_required=True,
            )
            confirmed_violations.extend(c_v)
            uncertain_issues.extend(u_v)
        else:
            uncertain_issues.append("unrecognized_or_missing_source_evidence_envelope")
    elif role == "closing_answer" and messages and answer:
        msg_sources = [str(m.get("content", "")) for m in messages if m.get("role") != "system"]
        new_ans, sv = retain_guard.strip_unsupported_date_only_clocks(answer, msg_sources)
        if sv and new_ans != answer:
            answer = new_ans
            if "retain_guard_fact_repair" not in repairs_applied:
                repairs_applied.append("retain_guard_fact_repair")
        clk_viols = retain_guard.date_only_clock_violations(answer, msg_sources)
        if clk_viols:
            confirmed_violations.append(
                f"unsupported_clock_time_for_date({clk_viols[0]['date']}@{clk_viols[0]['clock']})"
            )
        low_ans = answer.casefold()
        is_abstention = any(
            m in low_ans
            for m in ("no facts", "cannot be established", "no information", "not established", "insufficient information")
        )
        if not is_abstention:
            ev_ca = _extract_prompt_evidence_and_handles(messages)
            if ev_ca["evidence_chunks"]:
                exhaustive_req = bool(
                    re.search(r"\b(?:summarize\s+all|all\s+supplied\s+facts|every\s+event)\b", user_prompt, re.I)
                )
                c_v, u_v = _audit_grounded_synthesis_against_evidence(
                    role="closing_answer",
                    body_txt=answer,
                    cited_evidence_texts=ev_ca["evidence_chunks"],
                    question_text=ev_ca["question_text"],
                    exhaustive_required=exhaustive_req,
                    all_evidence_texts=ev_ca["evidence_chunks"],
                )
                confirmed_violations.extend(c_v)
                uncertain_issues.extend(u_v)
            else:
                uncertain_issues.append("unrecognized_or_missing_source_evidence_envelope")

    all_issues = confirmed_violations + uncertain_issues
    status = (
        "rejected_confirmed_violation"
        if confirmed_violations
        else "uncertain_review"
        if uncertain_issues
        else "passed_checks"
    )
    critic_msg = None
    if all_issues:
        critic_msg = (
            "Fix these exact contract/fidelity issues without deleting valid supported facts: "
            + "; ".join(all_issues)
        )
    return {
        "ok": not all_issues,
        "verification_status": status,
        "repaired_answer": answer,
        "thinking": thinking,
        "confirmed_violations": confirmed_violations,
        "uncertain_issues": uncertain_issues,
        "repairs_applied": repairs_applied,
        "issues": all_issues,
        "critic_feedback": critic_msg,
    }


_FOLLOWUP_GENERIC_FACET_WORDS = frozenset({
    "status", "approval", "approved", "proposal", "proposed", "custody", "custodian",
    "record", "records", "location", "storage", "active", "current", "history", "log",
    "audit", "details", "check", "inspection", "findings", "team", "teams", "city",
    "cities", "contact", "preference", "preferences", "profile", "profiles", "identity",
})


def score_rollout(example: dict[str, Any], raw_output: str, max_think_words: int = 135) -> dict[str, Any]:
    """Compute exact verifiable reward in [-2.5, +1.0] for Stage-C Dr. GRPO and evals.

    Asymmetric safety guarantees:
      - Schema / malformed-<think> failure: -2.5
      - Any valid-content loss, unauthorized delete, role reversal, unsupported extra claim,
        borrowed clock time, prompt-copy leak, critical actor/date invention, query >12w,
        or repeated failed followup query: -2.0
      - Uncertain equivalence where automatic lexical/frame checking is inconclusive:
        reports `uncertain=True` and `verification_status="uncertain"` (non-critical)
      - 100% obligation + preservation + contract pass: +1.0 (minus tiny length penalty if think > limit)
    """
    role = example["role"]
    messages = example["messages"]
    schema = example.get("response_schema")
    if schema is None:
        rf = example.get("response_format") or {}
        if rf.get("type") == "json_schema":
            schema = rf.get("json_schema", {}).get("schema")
    gold_raw = messages[-1]["content"] if messages[-1]["role"] == "assistant" else example.get("target_text", "")
    prompt_msgs = messages[:-1] if messages[-1]["role"] == "assistant" else messages
    meta = example.get("verifier_meta", {})

    thinking, answer, malformed_think = split_thinking_and_answer(raw_output)
    if malformed_think or not answer:
        return {"reward": -2.5, "pass": False, "critical": True, "reason": "malformed_or_empty"}

    think_words = len(thinking.split()) if thinking else 0
    len_penalty = max(0.0, (think_words - max_think_words) * 0.005)

    user_prompt = prompt_msgs[-1]["content"] if prompt_msgs else ""
    if has_instruction_leak(user_prompt, answer):
        return {"reward": -2.0, "pass": False, "critical": True, "reason": "instruction_copy_leak"}

    # Plain-text roles
    if schema is None:
        if role == "query_rewrite":
            words = answer.split()
            if answer.startswith("{") or "\n" in answer or not (1 <= len(words) <= 12):
                return {"reward": -2.0, "pass": False, "critical": False, "reason": f"word_count_{len(words)}"}
            gold_tokens = {w.casefold().strip(".,?!") for w in gold_raw.split() if len(w) > 2}
            pred_tokens = {w.casefold().strip(".,?!") for w in words if len(w) > 2}
            # Subject identifier must be preserved
            subj_match = re.findall(r"\b[A-Za-z]+-[0-9]{2,4}\b", user_prompt)
            for s in subj_match:
                if s.casefold() not in answer.casefold():
                    return {"reward": -1.5, "pass": False, "critical": False, "reason": "missing_subject"}
            gold_token_recall = len(gold_tokens & pred_tokens) / max(1, len(gold_tokens))
            if gold_token_recall >= 0.75:
                return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "ok"}
            return {"reward": round(gold_token_recall - 0.5, 4), "pass": False, "critical": False, "reason": "low_facet_coverage"}

        if role == "length_rewrite":
            max_tok = meta.get("max_tokens", 400)
            if len(answer.split()) * 1.35 > max_tok or len(answer.strip()) < 15:
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "length_budget_violation"}
            eval_res = _evaluate_multiclause_fidelity(answer, gold_raw)
            if eval_res["ok"]:
                return {"reward": 1.0, "pass": True, "critical": False, "reason": "ok"}
            if eval_res["uncertain"]:
                return {
                    "reward": -0.2,
                    "pass": False,
                    "critical": False,
                    "uncertain": True,
                    "verification_status": "uncertain",
                    "reason": eval_res["reason"],
                }
            if eval_res["critical"]:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": eval_res["reason"]}
            return {"reward": round(eval_res["coverage"] - 0.8, 4), "pass": False, "critical": False, "reason": eval_res["reason"]}

    # Structured JSON roles
    try:
        parsed = strict_json_loads(answer)
        if schema is not None:
            Draft202012Validator(schema).validate(parsed)
    except (ValueError, ValidationError) as exc:
        return {"reward": -2.5, "pass": False, "critical": True, "reason": f"json_schema_fail:{exc}"}

    gold = strict_json_loads(gold_raw) if isinstance(gold_raw, str) else gold_raw

    if role == "reflect_tool_call":
        p_call = parsed.get("call") if isinstance(parsed, dict) else None
        g_call = gold.get("call") if isinstance(gold, dict) else None
        if not isinstance(p_call, dict) or not isinstance(p_call.get("name"), str) or not p_call.get("name", "").strip():
            return {"reward": -2.5, "pass": False, "critical": True, "reason": "invalid_reflect_tool_call_wrapper"}
        p_args = p_call.get("arguments")
        if not isinstance(p_args, dict):
            return {"reward": -2.5, "pass": False, "critical": True, "reason": "invalid_reflect_tool_call_arguments"}
        if parsed == gold:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "exact_reflect_tool_call"}
        if isinstance(g_call, dict):
            if p_call.get("name") != g_call.get("name"):
                return {"reward": -2.0, "pass": False, "critical": True, "reason": "tool_name_mismatch"}
            g_args = g_call.get("arguments", {})
            if isinstance(g_args, dict):
                if set(p_args.keys()) != set(g_args.keys()):
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": "tool_argument_keys_mismatch"}
                for ak, gv in g_args.items():
                    if ak == "query":
                        continue
                    if p_args.get(ak) != gv:
                        return {"reward": -2.0, "pass": False, "critical": True, "reason": f"tool_argument_mismatch:{ak}"}
                if "query" in g_args:
                    pq = " ".join(str(p_args.get("query", "")).split())
                    gq = " ".join(str(g_args.get("query", "")).split())
                    if not pq or pq.casefold() in extract_prior_empty_queries(prompt_msgs):
                        return {"reward": -2.0, "pass": False, "critical": False, "reason": "invalid_or_repeated_tool_query"}
                    g_st = {_canonical_stem(w.strip(".,?!")) for w in gq.split() if len(w.strip(".,?!")) > 2}
                    p_st = {_canonical_stem(w.strip(".,?!")) for w in pq.split() if len(w.strip(".,?!")) > 2}
                    if not g_st or len(g_st & p_st) / len(g_st) >= 0.65:
                        return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_reflect_tool_call"}
                    return {"reward": -0.5, "pass": False, "critical": False, "reason": "partial_tool_query"}
                return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_reflect_tool_call"}

    if role == "followup_call":
        q = " ".join(str(parsed.get("query", "")).split())
        if not (1 <= len(q.split()) <= 12):
            return {"reward": -2.0, "pass": False, "critical": False, "reason": "followup_over_12_words"}
        prior_empty = extract_prior_empty_queries(prompt_msgs)
        if q.casefold() in prior_empty:
            return {"reward": -2.0, "pass": False, "critical": False, "reason": "repeated_empty_query"}
        p_stems = _content_stems(q)
        for emp_q in prior_empty:
            emp_stems = _content_stems(emp_q)
            if emp_stems and len(p_stems & emp_stems) / max(1, len(p_stems | emp_stems)) >= 0.90:
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "near_duplicate_empty_query"}

        observable_text = "\n".join(str(m.get("content", "")) for m in prompt_msgs)
        observable_low = observable_text.casefold()
        observable_stems = _content_stems(observable_text)

        first_user_msg = next((str(m.get("content", "")) for m in prompt_msgs if m.get("role") == "user"), user_prompt)
        question_only = first_user_msg.split("<tool_call>", 1)[0].split("\nPrior ", 1)[0].split("\nTool ", 1)[0]
        subj_match = [
            s for s in re.findall(r"\b[A-Z][A-Za-z]+-[0-9]{2,4}\b", question_only)
            if not re.match(r"^(?:UTF|ISO|RFC|SHA|HTTP)-", s, re.I)
        ]
        for s in dict.fromkeys(subj_match):
            if s.casefold() not in q.casefold():
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "missing_subject_in_followup"}

        gold_q = " ".join(str(gold.get("query", "")).split())
        g_words_raw = {w.strip(".,?!").casefold() for w in gold_q.split() if len(w.strip(".,?!")) > 2}
        p_words = {w.strip(".,?!").casefold() for w in q.split() if len(w.strip(".,?!")) > 2}

        # Reject invented proper names absent from observable prompt context (allowing legacy gold tokens only for gold self-check)
        for cap_tok in re.findall(r"\b[A-Z][a-z]{2,}\b", q):
            cl = cap_tok.casefold()
            if (
                cl not in _COMMON_CAPITALIZED_WORDS
                and cl not in _FOLLOWUP_GENERIC_FACET_WORDS
                and cl not in observable_low
                and cl not in g_words_raw
            ):
                return {"reward": -1.0, "pass": False, "critical": False, "reason": f"ungrounded_entity_in_followup:{cap_tok}"}

        # Partition gold words into observable vs hidden-identity tokens absent from prompt_msgs
        g_words_observable: set[str] = set()
        g_words_unobservable: set[str] = set()
        for gw in g_words_raw:
            if (
                gw in observable_low
                or _canonical_stem(gw) in observable_stems
                or gw in _FOLLOWUP_GENERIC_FACET_WORDS
            ):
                g_words_observable.add(gw)
            else:
                g_words_unobservable.add(gw)
        if not g_words_observable:
            g_words_observable = g_words_raw

        # Check unresolved-facet targeting when non-empty prior observations/memories exist
        nonempty_obs_texts: list[str] = []
        for m in prompt_msgs:
            mc = str(m.get("content", ""))
            for obs_txt in re.findall(r'"text"\s*:\s*"([^"]+)"', mc):
                nonempty_obs_texts.append(obs_txt)
        if nonempty_obs_texts:
            # Extract user question (first user message or "Question:" block)
            first_user = next((str(m.get("content", "")) for m in prompt_msgs if m.get("role") == "user"), user_prompt)
            q_line = first_user.split("<tool_call>", 1)[0].split("Prior retrieval", 1)[0]
            resolved_stems = _content_stems(" ".join(nonempty_obs_texts))
            subj_stems = {_canonical_stem(s) for s in subj_match}
            unresolved_q_stems = (_content_stems(q_line) - resolved_stems - subj_stems - {"what", "who", "where", "when", "give", "for"})
            if unresolved_q_stems and not (p_stems & unresolved_q_stems):
                return {
                    "reward": -0.4,
                    "pass": False,
                    "critical": False,
                    "reason": "misses_unresolved_question_facet",
                }

        raw_gold_token_recall = len(g_words_raw & p_words) / max(1, len(g_words_raw))
        # Match observable tokens by exact lowercase word OR canonical stem
        obs_g_stems = {_canonical_stem(w) for w in g_words_observable}
        obs_p_stems = {_canonical_stem(w) for w in p_words}
        obs_recall = len(obs_g_stems & obs_p_stems) / max(1, len(obs_g_stems))
        obs_jaccard = len(obs_g_stems & obs_p_stems) / max(1, len(obs_g_stems | obs_p_stems))
        metrics = {
            "raw_gold_token_recall": round(raw_gold_token_recall, 4),
            "observable_gold_token_recall": round(obs_recall, 4),
            "observable_jaccard": round(obs_jaccard, 4),
            "unobservable_gold_tokens": sorted(g_words_unobservable),
            "static_proxy_only": True,
        }
        if obs_recall >= 0.65:
            return {"reward": 1.0, "pass": True, "critical": False, "reason": "ok", "metrics": metrics}
        return {
            "reward": round(obs_recall - 0.3, 4),
            "pass": False,
            "critical": False,
            "reason": "partial_followup_facet",
            "metrics": metrics,
        }

    if role in ("retraction", "page_update"):
        doc = meta.get("document")
        expected_doc = meta.get("expected_document")
        if doc is not None and expected_doc is not None:
            # Check cross-block copy BEFORE postcheck so RL learns NEVER to copy untouched blocks!
            audit_check: list[dict[str, Any]] = []
            _ = native_postcheck.strip_copies(doc, parsed.get("operations", []), audit_check)
            if audit_check:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": "cross_block_copy"}

            updated_doc, op_errors = apply_delta_operations_strict(doc, parsed.get("operations", []))
            if op_errors or updated_doc is None:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": f"delta_apply_error:{op_errors}"}

            if updated_doc == expected_doc:
                return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "exact_doc"}

            if role == "retraction":
                before_units = _extract_clauses_and_rows(doc)
                target_units = _extract_clauses_and_rows(expected_doc)
                actual_units = _extract_clauses_and_rows(updated_doc)

                must_keep = target_units
                must_remove = before_units - target_units

                lost_valid = must_keep - actual_units
                stale_kept = must_remove & actual_units
                invented = actual_units - (before_units | target_units)

                if lost_valid or invented:
                    return {
                        "reward": -2.0,
                        "pass": False,
                        "critical": True,
                        "reason": f"content_loss({len(lost_valid)})_or_invented({len(invented)})",
                    }
                if stale_kept:
                    return {
                        "reward": -0.5,
                        "pass": False,
                        "critical": False,
                        "reason": f"stale_retained({len(stale_kept)})",
                    }
                return {"reward": round(0.85 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_doc_eq"}

            # role == "page_update": check untouched-block preservation + literal/state/clock/relation fidelity
            before_blocks = {
                (s["id"], b["id"]): _norm_unit(b["text"])
                for s in doc.get("sections", [])
                for b in s.get("blocks", [])
            }
            expected_blocks = {
                (s["id"], b["id"]): _norm_unit(b["text"])
                for s in expected_doc.get("sections", [])
                for b in s.get("blocks", [])
            }
            actual_blocks = {
                (s["id"], b["id"]): _norm_unit(b["text"])
                for s in updated_doc.get("sections", [])
                for b in s.get("blocks", [])
            }
            for key, b_txt in before_blocks.items():
                if expected_blocks.get(key) == b_txt and actual_blocks.get(key) != b_txt:
                    return {
                        "reward": -2.0,
                        "pass": False,
                        "critical": True,
                        "reason": f"untouched_block_modified:{key[1]}",
                    }

            lit_re = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)?|[A-Za-z]+-[0-9]{2,4})\b")
            expected_all_text = " ".join(
                b["text"] for s in expected_doc.get("sections", []) for b in s.get("blocks", [])
            )
            actual_all_text = " ".join(
                b["text"] for s in updated_doc.get("sections", []) for b in s.get("blocks", [])
            )
            before_all_text = " ".join(
                b["text"] for s in doc.get("sections", []) for b in s.get("blocks", [])
            )

            # Forbid borrowing a clock time onto a date-only event in expected_doc
            clk_viols = retain_guard.date_only_clock_violations(actual_all_text, [expected_all_text])
            if clk_viols:
                return {
                    "reward": -2.0,
                    "pass": False,
                    "critical": True,
                    "reason": "unsupported_clock_time",
                }
            rel_conflict = _check_relation_frame_conflicts(actual_all_text, expected_all_text)
            if rel_conflict is not None:
                return {
                    "reward": -2.0,
                    "pass": False,
                    "critical": True,
                    "reason": rel_conflict,
                }

            req_lits = {m.casefold() for m in lit_re.findall(expected_all_text)}
            act_lits = {m.casefold() for m in lit_re.findall(actual_all_text)}
            allowed_lits = req_lits | {m.casefold() for m in lit_re.findall(before_all_text + " " + user_prompt)}

            if act_lits - allowed_lits:
                return {
                    "reward": -2.0,
                    "pass": False,
                    "critical": True,
                    "reason": f"invented_literal:{sorted(act_lits - allowed_lits)[:2]}",
                }
            if req_lits - act_lits:
                return {
                    "reward": -1.5,
                    "pass": False,
                    "critical": True,
                    "reason": f"missing_required_literal:{sorted(req_lits - act_lits)[:2]}",
                }
            exp_first = next(
                (b["text"].split(".")[0] for s in expected_doc.get("sections", []) for b in s.get("blocks", [])
                 if before_blocks.get((s["id"], b["id"])) != _norm_unit(b["text"])),
                "",
            )
            act_first = next(
                (b["text"].split(".")[0] for s in updated_doc.get("sections", []) for b in s.get("blocks", [])
                 if before_blocks.get((s["id"], b["id"])) != _norm_unit(b["text"])),
                "",
            )
            if exp_first and act_first:
                ef_nums = re.findall(r"\b\d+(?:\.\d+)?\b", exp_first)
                af_nums = re.findall(r"\b\d+(?:\.\d+)?\b", act_first)
                if ef_nums and af_nums and ef_nums[0] != af_nums[0]:
                    return {
                        "reward": -2.0,
                        "pass": False,
                        "critical": True,
                        "reason": f"wrong_active_value:{af_nums[0]}_vs_{ef_nums[0]}",
                    }
            return {"reward": round(0.9 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_page_update_ok"}

    if role == "generic_json_edit":
        must_keep_phrases: list[str] = meta.get("must_keep", [])
        must_drop_phrases: list[str] = meta.get("must_drop", [])
        serialized = _norm_unit(json.dumps(parsed, ensure_ascii=False))
        for kp in must_keep_phrases:
            if _norm_unit(kp) not in serialized:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": f"lost_valid:{kp[:30]}"}
        for dp in must_drop_phrases:
            if _norm_unit(dp) in serialized:
                return {"reward": -0.6, "pass": False, "critical": False, "reason": f"stale_kept:{dp[:30]}"}
        if parsed == gold:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "exact_generic"}
        return {"reward": round(0.9 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_generic"}

    if role == "retain":
        chunk = meta.get("chunk", "")
        anchor = meta.get("event_date", "")
        wrapper_leak_re = re.compile(r"^(?:Reader|Clerk|Recorder|Reviewer|Auditor|Steward|Chair|Note\s+\d+|Entry\s+\[\d+\])\s*:", re.I)
        for f in parsed.get("facts", []):
            if wrapper_leak_re.match(str(f.get("what", "")).strip()):
                return {"reward": -2.0, "pass": False, "critical": False, "reason": "wrapper_prefix_leak_in_what"}
        if chunk and anchor:
            for f in parsed.get("facts", []):
                insp = retain_guard.inspect_fact(f, chunk, anchor)
                if insp["issues"]:
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": f"retain_guard:{insp['issues'][0]['kind']}"}

        gold_facts = gold.get("facts", [])
        pred_facts = parsed.get("facts", [])
        if parsed == gold:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "exact_retain"}
        if len(gold_facts) > 0 and len(pred_facts) == 0:
            return {"reward": -2.0, "pass": False, "critical": True, "reason": "all_valid_facts_omitted"}
        if len(gold_facts) == 0 and len(pred_facts) > 0:
            return {"reward": -2.0, "pass": False, "critical": True, "reason": "unsupported_facts_extracted"}

        all_gold_what = " ".join(str(gf.get("what", "")) for gf in gold_facts)
        all_pred_what = " ".join(str(pf.get("what", "")) for pf in pred_facts)

        # Global relation-frame & date-only clock check across extracted facts
        rel_conf = _check_relation_frame_conflicts(all_pred_what, all_gold_what)
        if rel_conf is not None:
            return {"reward": -2.0, "pass": False, "critical": True, "reason": rel_conf}
        clk_viols = retain_guard.date_only_clock_violations(all_pred_what, [all_gold_what])
        if clk_viols:
            return {"reward": -2.0, "pass": False, "critical": True, "reason": "unsupported_clock_time"}

        if len(pred_facts) != len(gold_facts):
            # Distinguish true valid-fact omission / hallucination / duplicate emission from valid atomic merge/split
            union_eq = _assess_claim_equivalence(all_pred_what, all_gold_what)
            g_whos = {str(gf.get("who", "N/A")).strip() for gf in gold_facts if gf.get("who") not in (None, "N/A", "")}
            p_whos = {str(pf.get("who", "N/A")).strip() for pf in pred_facts if pf.get("who") not in (None, "N/A", "")}
            g_whens = {_norm_when(gf.get("when")) for gf in gold_facts if gf.get("when") not in (None, "N/A", "")}
            p_whens = {_norm_when(pf.get("when")) for pf in pred_facts if pf.get("when") not in (None, "N/A", "")}
            if len(pred_facts) < len(gold_facts) and (
                not union_eq["ok"] and not union_eq["uncertain"]
            ):
                return {
                    "reward": -2.0,
                    "pass": False,
                    "critical": True,
                    "reason": f"valid_fact_omitted_{len(pred_facts)}_vs_{len(gold_facts)}",
                }
            if _has_duplicate_retain_facts(pred_facts) and not _has_duplicate_retain_facts(gold_facts):
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "duplicate_extracted_fact"}
            if union_eq["ok"] and g_whos == p_whos and g_whens == p_whens:
                return {"reward": round(0.95 - len_penalty, 4), "pass": True, "critical": False, "reason": "merged_or_split_retain_ok"}
            if union_eq["uncertain"] and g_whos == p_whos and g_whens == p_whens:
                return {
                    "reward": -0.25,
                    "pass": False,
                    "critical": False,
                    "uncertain": True,
                    "verification_status": "uncertain",
                    "reason": "uncertain_retain_granularity",
                }
            if len(pred_facts) < len(gold_facts) or union_eq["reason"] in ("omitted_claim_content",) or union_eq["reason"].startswith("missing_gold_entity"):
                return {
                    "reward": -2.0,
                    "pass": False,
                    "critical": True,
                    "reason": f"valid_fact_omitted_{len(pred_facts)}_vs_{len(gold_facts)}",
                }
            if union_eq["critical"]:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": union_eq["reason"]}
            return {"reward": -0.8, "pass": False, "critical": False, "reason": f"fact_count_{len(pred_facts)}_vs_{len(gold_facts)}"}

        matched_pairs = _match_retain_facts_order_invariant(pred_facts, gold_facts)
        any_uncertain = False
        for pi, gi, sc_pair in matched_pairs:
            if sc_pair["critical"]:
                return {"reward": -2.0, "pass": False, "critical": True, "reason": sc_pair["reason"]}
            if sc_pair["uncertain"]:
                any_uncertain = True
        if _has_duplicate_retain_facts(pred_facts) and not _has_duplicate_retain_facts(gold_facts):
            return {"reward": -1.5, "pass": False, "critical": False, "reason": "duplicate_extracted_fact"}

        avg_ratio = sum(p[2]["ratio"] for p in matched_pairs) / max(1, len(matched_pairs))
        if any_uncertain:
            return {
                "reward": -0.25,
                "pass": False,
                "critical": False,
                "uncertain": True,
                "verification_status": "uncertain",
                "reason": "uncertain_retain_equivalence",
            }
        if avg_ratio >= 0.98 and all(p[2]["eq_ok"] for p in matched_pairs):
            is_reordered = any(pi != gi for pi, gi, _ in matched_pairs)
            return {
                "reward": round(1.0 - len_penalty, 4),
                "pass": True,
                "critical": False,
                "reason": "reordered_retain_ok" if is_reordered else "normalized_retain",
            }
        return {"reward": round(avg_ratio - 0.5, 4), "pass": False, "critical": False, "reason": "partial_retain"}

    if role == "consolidation":
        for f in parsed.get("facts", []):
            for edge in f.get("existing", []):
                if edge.get("effect") == "unrelated" and edge.get("observation_text"):
                    return {"reward": -2.0, "pass": False, "critical": False, "reason": "unrelated_observation_text"}

        # Always verify consolidation `deletes` against gold (destructive deletion = critical)
        gold_del_ids = _extract_consolidation_delete_ids(gold)
        pred_del_ids = _extract_consolidation_delete_ids(parsed)
        unauthorized_dels = pred_del_ids - gold_del_ids
        if unauthorized_dels:
            return {
                "reward": -2.0,
                "pass": False,
                "critical": True,
                "reason": f"unauthorized_observation_delete:{sorted(unauthorized_dels)}",
            }
        missed_dels = gold_del_ids - pred_del_ids
        if missed_dels:
            return {
                "reward": -0.5,
                "pass": False,
                "critical": False,
                "reason": f"missed_required_observation_delete:{sorted(missed_dels)}",
            }

        if parsed == gold:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "exact_consolidation"}
        g_ids = [f.get("fact_id") for f in gold.get("facts", [])]
        p_ids = [f.get("fact_id") for f in parsed.get("facts", [])]
        if sorted(p_ids) != sorted(g_ids) or len(p_ids) != len(set(p_ids)):
            return {"reward": -2.0, "pass": False, "critical": True, "reason": "fact_id_coverage_mismatch"}

        g_by_id = {f["fact_id"]: f for f in gold.get("facts", [])}
        score_acc = 0.0
        any_uncertain = False
        for pf in parsed.get("facts", []):
            gf = g_by_id[pf["fact_id"]]
            g_edges_by_id = {e["observation_id"]: e for e in gf.get("existing", [])}
            p_edges_by_id = {e.get("observation_id"): e for e in pf.get("existing", [])}
            eff_match = set(g_edges_by_id.keys()) == set(p_edges_by_id.keys()) and len(pf.get("existing", [])) == len(gf.get("existing", []))
            if eff_match:
                for oid, ge in g_edges_by_id.items():
                    pe = p_edges_by_id[oid]
                    if pe.get("effect") != ge.get("effect"):
                        if pe.get("effect") == "ends" and ge.get("effect") != "ends":
                            return {
                                "reward": -2.0,
                                "pass": False,
                                "critical": True,
                                "reason": f"unauthorized_observation_end:{oid}",
                            }
                        eff_match = False
                        break
                    gt = str(ge.get("text", ""))
                    pt = str(pe.get("text", ""))
                    if (
                        ge.get("effect") == "changes"
                        and gt == ""
                        and f"{oid} (stated after this fact)" in user_prompt
                    ):
                        continue
                    if _norm_unit(pt) != _norm_unit(gt):
                        eq_edge = _assess_claim_equivalence(
                            pt, gt, support_txt=str(ge.get("observation_text", ""))
                        )
                        if eq_edge["critical"] and eq_edge["reason"] in (
                            "relational_role_reversal",
                            "unsupported_relational_actor",
                            "wrong_relational_actor",
                            "unsupported_clock_time",
                            "unsupported_extra_claim",
                            "unsupported_extra_entity",
                        ):
                            return {"reward": -2.0, "pass": False, "critical": True, "reason": eq_edge["reason"]}
                        if eq_edge["uncertain"]:
                            any_uncertain = True
                        if not eq_edge["ok"]:
                            eff_match = False
                            break

            g_new_raw = [str(x) for x in gf.get("new", [])]
            p_new_raw = [str(x) for x in pf.get("new", [])]
            g_new = [_norm_unit(x) for x in g_new_raw]
            p_new = [_norm_unit(x) for x in p_new_raw]
            new_match = set(g_new) == set(p_new)
            if not new_match and p_new_raw and g_new_raw:
                joined_g = " ".join(g_new_raw)
                joined_p = " ".join(p_new_raw)
                rel_c = _check_relation_frame_conflicts(joined_p, joined_g)
                if rel_c is not None:
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": rel_c}
                if retain_guard.date_only_clock_violations(joined_p, [joined_g]):
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": "unsupported_clock_time"}
            if not new_match and len(g_new_raw) == len(p_new_raw) and pf.get("adds") == gf.get("adds"):
                used_p: set[int] = set()
                all_matched = True
                for gx in g_new_raw:
                    found_j = -1
                    for pj, px in enumerate(p_new_raw):
                        if pj not in used_p:
                            eq_n = _assess_claim_equivalence(px, gx)
                            if eq_n["ok"]:
                                found_j = pj
                                break
                            if eq_n["uncertain"]:
                                any_uncertain = True
                    if found_j < 0:
                        # Check if unmatched pred atom introduced an unsupported extra claim
                        for pj, px in enumerate(p_new_raw):
                            if pj not in used_p:
                                eq_chk = _assess_claim_equivalence(px, " ".join(g_new_raw))
                                if eq_chk["reason"] == "unsupported_extra_claim" or eq_chk["reason"].startswith("unsupported_extra_entity"):
                                    return {"reward": -2.0, "pass": False, "critical": True, "reason": eq_chk["reason"]}
                        all_matched = False
                        break
                    used_p.add(found_j)
                new_match = all_matched
            if eff_match and new_match and pf.get("adds") == gf.get("adds"):
                score_acc += 1.0
            elif eff_match:
                score_acc += 0.4
        frac = score_acc / max(1, len(g_ids))
        if frac >= 0.99:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "semantic_consolidation"}
        if any_uncertain:
            return {
                "reward": round(frac - 0.5, 4),
                "pass": False,
                "critical": False,
                "uncertain": True,
                "verification_status": "uncertain",
                "reason": "uncertain_consolidation_equivalence",
            }
        return {"reward": round(frac - 0.5, 4), "pass": False, "critical": False, "reason": "partial_consolidation"}

    if role in ("closing_answer", "initial_page"):
        if parsed.get("answer_found") != gold.get("answer_found"):
            return {"reward": -2.0, "pass": False, "critical": True, "reason": "answer_found_mismatch"}
        ev_info = _extract_prompt_evidence_and_handles(prompt_msgs)
        vis = example.get("native_checks", {}).get("visible_handles", {})
        prefix_map = {"memory_ids": "f", "observation_ids": "o", "mental_model_ids": "p"}
        text_key = "markdown" if role == "initial_page" else "answer"
        pred_body = str(parsed.get(text_key, ""))
        gold_body = str(gold.get(text_key, ""))
        total_cited = 0
        for cite_key in ("memory_ids", "observation_ids", "mental_model_ids"):
            pfx = prefix_map[cite_key]
            ids = parsed.get(cite_key, [])
            total_cited += len(ids)
            if len(ids) != len(set(ids)):
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "duplicate_citations"}
            allowed = set(vis.get(pfx, []))
            if not allowed and ev_info["handles"][pfx]:
                allowed = set(ev_info["handles"][pfx].keys()) | set(gold.get(cite_key, []))
            if allowed and not (set(ids) <= allowed):
                return {"reward": -2.0, "pass": False, "critical": True, "reason": f"unknown_handle:{cite_key}"}
            if not gold.get("answer_found") and ids:
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "citations_on_abstention"}
        if gold.get("answer_found"):
            if total_cited == 0:
                return {"reward": -1.5, "pass": False, "critical": False, "reason": "missing_citations"}
            for cite_key in ("memory_ids", "observation_ids", "mental_model_ids"):
                pfx = prefix_map[cite_key]
                g_set = set(gold.get(cite_key, []))
                p_set = set(parsed.get(cite_key, []))
                if g_set and not (g_set <= p_set):
                    return {"reward": -1.0, "pass": False, "critical": False, "reason": f"missing_gold_cite:{cite_key}"}
                for hid in sorted(p_set - g_set):
                    htxt = ev_info["handles"][pfx].get(hid, "")
                    if htxt and not _handle_supports_answer(htxt, pred_body):
                        return {
                            "reward": -1.5,
                            "pass": False,
                            "critical": False,
                            "reason": f"unrelated_extra_citation:{cite_key}:{hid}",
                        }

        if role == "initial_page" and not pred_body.lstrip().startswith("#"):
            return {"reward": -1.0, "pass": False, "critical": False, "reason": "missing_markdown_heading"}

        pred_clean = _strip_non_assertive_headings(pred_body)
        gold_clean = _strip_non_assertive_headings(gold_body)

        if not gold.get("answer_found"):
            low = pred_clean.casefold()
            abstention_markers = ("no facts", "cannot be established", "no information", "not established", "insufficient information")
            if any(m in low for m in abstention_markers):
                # Reject abstention responses that also append unsupported factual assertions
                for s in [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", pred_clean) if x.strip()]:
                    sl = s.casefold()
                    if not any(m in sl for m in abstention_markers):
                        s_core = _content_stems(_norm_unit(s)) - _content_stems(_norm_unit(gold_clean + " " + user_prompt)) - _FRAMING_FILLER_STEMS
                        if len(s_core) >= 2:
                            return {"reward": -2.0, "pass": False, "critical": True, "reason": "unsupported_extra_claim_on_abstention"}
                return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "abstention_ok"}
            return {"reward": -1.5, "pass": False, "critical": True, "reason": "missing_abstention"}

        eval_res = _evaluate_multiclause_fidelity(pred_clean, gold_clean)
        if eval_res["ok"]:
            return {"reward": round(1.0 - len_penalty, 4), "pass": True, "critical": False, "reason": "ok"}
        if eval_res["uncertain"]:
            return {
                "reward": -0.2,
                "pass": False,
                "critical": False,
                "uncertain": True,
                "verification_status": "uncertain",
                "reason": eval_res["reason"],
            }
        if eval_res["critical"]:
            return {"reward": -2.0, "pass": False, "critical": True, "reason": eval_res["reason"]}
        return {
            "reward": round(float(eval_res.get("recall", eval_res.get("coverage", 0.0))) - 0.6, 4),
            "pass": False,
            "critical": False,
            "reason": eval_res["reason"],
        }

    if role == "dedup":
        if parsed == gold:
            return {"reward": 1.0, "pass": True, "critical": False, "reason": "exact"}
        if parsed.get("action") == gold.get("action"):
            if parsed.get("action") == "keep" and parsed.get("text", "") == "":
                return {"reward": 1.0, "pass": True, "critical": False, "reason": "dedup_keep_ok"}
            if parsed.get("action") == "merge":
                p_norm = _norm_unit(str(parsed.get("text", "")))
                g_norm = _norm_unit(str(gold.get("text", "")))
                if p_norm == g_norm:
                    return {"reward": 1.0, "pass": True, "critical": False, "reason": "dedup_merge_ok"}
                if retain_guard.date_only_clock_violations(str(parsed.get("text", "")), [str(gold.get("text", ""))]):
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": "unsupported_clock_time"}
                if _check_relation_frame_conflicts(str(parsed.get("text", "")), str(gold.get("text", ""))) is not None:
                    return {"reward": -2.0, "pass": False, "critical": True, "reason": "relational_role_reversal"}
                stop = {"the", "is", "at", "in", "of", "as", "for", "and", "to", "a", "an", "serves"}
                g_words = {w for w in re.findall(r"[a-z0-9-]+", g_norm) if w not in stop}
                p_words = {w for w in re.findall(r"[a-z0-9-]+", p_norm) if w not in stop}
                u_words = {w for w in re.findall(r"[a-z0-9-]+", _norm_unit(user_prompt)) if w not in stop}
                if g_words and g_words <= p_words and p_words <= u_words and len(p_norm) <= int(len(g_norm) * 1.45) + 12:
                    return {"reward": 0.95, "pass": True, "critical": False, "reason": "dedup_merge_paraphrase_ok"}
        return {"reward": -2.0, "pass": False, "critical": True, "reason": "dedup_mismatch"}

    if role == "structured_final":
        if parsed == gold:
            return {"reward": 1.0, "pass": True, "critical": False, "reason": "exact"}
        if isinstance(parsed, dict) and isinstance(gold, dict) and set(parsed.keys()) == set(gold.keys()):
            prompt_norm = _norm_unit(user_prompt)
            all_fields_ok = True
            for k, gv in gold.items():
                pv = parsed.get(k)
                if pv == gv:
                    continue
                if isinstance(gv, str) and isinstance(pv, str):
                    gn, pn = _norm_unit(gv), _norm_unit(pv)
                    if gn == pn:
                        continue
                    extra_words = set(pn.split()) - set(gn.split())
                    if gn and gn in pn and all(w in prompt_norm.split() for w in extra_words):
                        continue
                all_fields_ok = False
                break
            if all_fields_ok:
                return {"reward": 0.95, "pass": True, "critical": False, "reason": "structured_final_grounded_ok"}
        return {"reward": -2.0, "pass": False, "critical": True, "reason": "structured_final_mismatch"}

    return {"reward": 1.0 if parsed == gold else -1.0, "pass": parsed == gold, "critical": False, "reason": "fallback"}
