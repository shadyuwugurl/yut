"""Offline source-bound actor/date review, with non-destructive repair proposals.

Recognizes a deliberately limited English relation grammar. This is neither a
general entailment model nor a configured Hindsight hook. Typed date checks need
the raw extraction response; v1.2.1's memory-review hook does not expose them.
Unknown/ambiguous bindings stay unchanged and are reported for review.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import re

NAME = r'[A-Z][\w-]*(?: [A-Z][\w-]*)*'
ROLE_PREFIX = r'(?:(?:technician|engineer|operator|inspector|specialist|steward|custodian|auditor)\s+)?'
VERB = r'stores|stored|store|moves|moved|move|places|placed|place'
ACTIVE = re.compile(rf'\b{ROLE_PREFIX}(?P<actor>{NAME}) (?P<verb>{VERB}) (?P<object>[^.;|\n]+?) (?:in|at|to) (?P<location>[^.;|\n]+)')
PASSIVE = re.compile(rf'(?P<object>[^.;|\n]+?) (?:is|was) (?P<verb>stored|moved|placed) (?:in|at|to) (?P<location>[^.;|\n]+?)(?: by {ROLE_PREFIX}(?P<actor>{NAME}))?(?=[.;|\n]|$)')
EVENT_VERBS = r'(?:(?:completed|conducted|performed) an? (?:inspection|calibration|upgrade|check|audit) of|inspected|checked|upgraded|calibrated|repaired|serviced|installed|replaced)'
EVENT = re.compile(rf'\b{ROLE_PREFIX}(?P<actor>{NAME}) {EVENT_VERBS} (?P<object>[^.;,|\n]+?)(?= to | in | at | on |\.|;|,|\||\n|$)')
OWNERSHIP = re.compile(rf'\b(?P<actor>{NAME}) owns\b')
ACTIVE_OWNS = re.compile(rf'\b(?P<owner>{NAME}) owns (?P<owned>[^.;,\n]+?)(?=\s+and\s+|\.|;|,|\||\n|$)')
PASSIVE_OWNED = re.compile(rf'(?P<owned>[^.;,\n]+?) is owned by (?P<owner>{NAME})(?=\s+and\s+|\.|;|,|\||\n|$)')
WEEKDAY = r'(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?'
MONTH = r'(?:January|February|March|April|May|June|July|August|September|October|November|December)'
DATE = re.compile(WEEKDAY + rf'(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}} {MONTH} \d{{4}}|{MONTH} \d{{1,2}},? \d{{4}})', re.I)
ISO_STAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})')
PROSE_CLOCK = re.compile(
    r'\bat\s+(?P<hm>\d{1,2}:\d{2})(?::\d{2})?(?:\s*(?P<tz>UTC|GMT|Z|a\.?m\.?|p\.?m\.?))?\b'
    r'|\b(?P<hm2>\d{1,2}:\d{2})(?::\d{2})?\s*(?P<tz2>UTC|GMT|Z|a\.?m\.?|p\.?m\.?)\b',
    re.I,
)
METADATA_LINE = re.compile(r'^\s*(?:Event Date|Timestamp|Anchor Date|Document Date|As Of)\s*:', re.I)
INLINE_METADATA = re.compile(
    r'\[(?:mentioned_at|occurred_at|occurred_start|occurred_end|timestamp|event_date)\s*[=:][^\]]+\]'
    r'|\((?:(?:mentioned_at|occurred_at|occurred_start|occurred_end|mentioned|occurred)\s*[=:][^)]+)\)'
    r'|"(?:mentioned_at|occurred_at|occurred_start|occurred_end|timestamp|event_date)"\s*:\s*"[^"]*"',
    re.I,
)
NONASSERTED = re.compile(r'\b(?:if|might|would|could|alleged|allegedly|not known|unknown|denies|denied|claims|claimed|did not)\b|\bmay (?:have|be|store|move|place|inspect|check|upgrade|calibrate)\b|["“”]', re.I)


def norm(text):
    return re.sub(r'^(?:the|a|an)\s+', '', text.strip(), flags=re.I)


def sentences(text):
    return [s.strip() for s in re.split(r'(?<=[.!?])\s+|\n', text) if s.strip()]


def relation(match):
    d = match.groupdict()
    verb = d['verb']
    verb = 'store' if verb.startswith('stor') else 'move' if verb.startswith('mov') else 'place'
    return (d.get('actor'), verb, norm(d['object']), d['location'].strip())


def _norm_hm(clock_str):
    parts = clock_str.strip().split(':')
    return f'{int(parts[0]):02d}:{int(parts[1]):02d}'


def extract_prose_clocks(text):
    without_stamps = ISO_STAMP.sub('', text or '')
    out = []
    for m in PROSE_CLOCK.finditer(without_stamps):
        hm = m.group('hm') or m.group('hm2')
        if hm:
            out.append(_norm_hm(hm))
    return out


def ownership_source(source):
    pairs = set()
    for sentence in sentences(source):
        if NONASSERTED.search(sentence):
            continue
        for m in ACTIVE_OWNS.finditer(sentence):
            ow, ob = norm(m['owner']), norm(m['owned'])
            if ob.lower() not in ('it', 'its', 'them'):
                pairs.add((ow.casefold(), ob.casefold(), m['owner'].strip(), norm(m['owned'])))
        for m in PASSIVE_OWNED.finditer(sentence):
            ow, ob = norm(m['owner']), norm(m['owned'])
            if ob.lower() not in ('it', 'its', 'them'):
                pairs.add((ow.casefold(), ob.casefold(), m['owner'].strip(), norm(m['owned'])))
    return pairs


def strip_metadata_noise(text):
    kept = []
    for line in (text or '').splitlines():
        if METADATA_LINE.match(line):
            continue
        kept.append(INLINE_METADATA.sub('', line))
    return '\n'.join(kept)


_DATE_TOKEN_PAT = (
    r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}\s+' + MONTH + r'|' + MONTH + r'\s+\d{1,2}|'
    r'Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b'
)
_DATE_CLAUSE_SPLIT = re.compile(
    r';\s+|,\s+(?=(?:[^,;\n]{0,65}\b)?on\s+' + _DATE_TOKEN_PAT + r')'
    r'|\s+(?:and|while|whereas|but)\s+(?=on\s+' + _DATE_TOKEN_PAT + r')',
    re.I,
)
DATE_DIRECT_CLOCK = re.compile(
    r'(?P<date>' + DATE.pattern + r')\s+(?:at\s+(?P<hm>\d{1,2}:\d{2})(?::\d{2})?(?:\s*(?:UTC|GMT|Z|a\.?m\.?|p\.?m\.?))?\b'
    r'|(?P<hm2>\d{1,2}:\d{2})(?::\d{2})?\s*(?:UTC|GMT|Z|a\.?m\.?|p\.?m\.?)\b)',
    re.I,
)


def _date_clauses(text):
    out = []
    for s in sentences(text or ''):
        for js in re.split(r'(?<=[.!?])["\']+(?=\s*[,}\]])', s):
            for cl in _DATE_CLAUSE_SPLIT.split(js):
                cl = cl.strip()
                if cl:
                    out.append(cl)
    return out


def _unpack_json_text_envelopes(text):
    """Append decoded string values of JSON prose fields (`text`, `chunk_text`, `content`,
    `markdown`, `answer`, `observation_text`, `what`) so JSON structural quotes around
    retrieved tool-result payloads do not trigger `NONASSERTED` quote filtering."""
    extras = []
    for m in re.finditer(
        r'"(?:text|chunk_text|content|markdown|answer|observation_text|what)"\s*:\s*"((?:\\.|[^"\\])*)"',
        text or '',
    ):
        try:
            val = json.loads('"' + m.group(1) + '"')
            if isinstance(val, str) and val.strip():
                extras.append(val)
        except ValueError:
            pass
    if extras:
        return (text or '') + '\n' + '\n'.join(extras)
    return text or ''


def _extract_metadata_clocks_by_date(source_texts):
    if isinstance(source_texts, str):
        source_texts = [source_texts]
    meta_clocks = {}
    for raw_src in source_texts:
        spans = [ln for ln in (raw_src or '').splitlines() if METADATA_LINE.match(ln)]
        spans.extend(m.group(0) for m in INLINE_METADATA.finditer(raw_src or ''))
        for sp in spans:
            for st in ISO_STAMP.finditer(sp):
                try:
                    dt = datetime.fromisoformat(st.group().replace('Z', '+00:00'))
                    d = dt.date()
                    meta_clocks.setdefault(d, set()).add(dt.strftime('%H:%M'))
                    meta_clocks.setdefault(d, set()).add(dt.astimezone(timezone.utc).strftime('%H:%M'))
                except ValueError:
                    pass
            for sm in re.finditer(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::\d{2})?', sp):
                d = parse_date(sm.group(1))
                if d is not None:
                    meta_clocks.setdefault(d, set()).add(sm.group(2))
    return meta_clocks


def date_only_clock_violations(text, source_texts):
    """Detect prose/ISO clock times attached to a calendar date whose source text had no such clock."""
    if isinstance(source_texts, str):
        source_texts = [source_texts]
    date_clocks = {}
    for raw_src in source_texts:
        clean_src = _unpack_json_text_envelopes(strip_metadata_noise(raw_src))
        for s in _date_clauses(clean_src):
            if NONASSERTED.search(s):
                continue
            s_without_iso = ISO_STAMP.sub('', s)
            s_dates = {parse_date(m.group()) for m in DATE.finditer(s_without_iso)}
            s_dates.discard(None)
            if len(s_dates) == 1:
                s_clocks = set(extract_prose_clocks(s_without_iso))
                for d in s_dates:
                    date_clocks.setdefault(d, set()).update(s_clocks)
            elif len(s_dates) > 1:
                for d in s_dates:
                    date_clocks.setdefault(d, set())
                for dm in DATE_DIRECT_CLOCK.finditer(s_without_iso):
                    d_obj = parse_date(dm.group('date'))
                    hm = dm.group('hm') or dm.group('hm2')
                    if d_obj is not None and hm:
                        date_clocks.setdefault(d_obj, set()).add(_norm_hm(hm))
            for st in ISO_STAMP.finditer(s):
                raw_iso = st.group()
                try:
                    dt = datetime.fromisoformat(raw_iso.replace('Z', '+00:00'))
                    d_iso = dt.date()
                    date_clocks.setdefault(d_iso, set())
                    # Ignore synthetic full-day endpoints 00:00:00 and 23:59:59
                    hms = dt.strftime('%H:%M:%S')
                    if hms not in ('00:00:00', '23:59:59'):
                        date_clocks[d_iso].add(dt.strftime('%H:%M'))
                        date_clocks[d_iso].add(dt.astimezone(timezone.utc).strftime('%H:%M'))
                except ValueError:
                    pass

    violations = []
    for s in _date_clauses(text or ''):
        if NONASSERTED.search(s):
            continue
        s_without_iso = ISO_STAMP.sub('', s)
        s_dates = [parse_date(m.group()) for m in DATE.finditer(s_without_iso)]
        s_dates = [d for d in s_dates if d is not None]
        uniq_dates = set(s_dates)
        if len(uniq_dates) > 1:
            for dm in DATE_DIRECT_CLOCK.finditer(s_without_iso):
                day = parse_date(dm.group('date'))
                hm = dm.group('hm') or dm.group('hm2')
                if day is None or not hm or day not in date_clocks:
                    continue
                clk = _norm_hm(hm)
                allowed_clocks = date_clocks[day]
                alt_12h = f'{(int(clk[:2]) + 12) % 24:02d}:{clk[3:]}'
                if clk not in allowed_clocks and alt_12h not in allowed_clocks:
                    violations.append({
                        'kind': 'unsupported_clock_time',
                        'date': day.isoformat(),
                        'clock': clk,
                        'allowed_clocks': sorted(allowed_clocks),
                        'sentence': s,
                    })
            continue
        if len(uniq_dates) != 1:
            continue
        day = s_dates[0]
        if day not in date_clocks:
            continue
        allowed_clocks = date_clocks[day]
        found_clocks = extract_prose_clocks(s_without_iso)
        for st in ISO_STAMP.finditer(s):
            try:
                dt = datetime.fromisoformat(st.group().replace('Z', '+00:00'))
                if dt.date() == day and dt.strftime('%H:%M:%S') not in ('00:00:00', '23:59:59'):
                    found_clocks.append(dt.strftime('%H:%M'))
            except ValueError:
                pass
        for clk in found_clocks:
            # Check both exact HH:MM and 12-hour modular equivalent only if allowed_clocks has PM time
            alt_12h = f'{(int(clk[:2]) + 12) % 24:02d}:{clk[3:]}'
            if clk not in allowed_clocks and alt_12h not in allowed_clocks:
                violations.append({
                    'kind': 'unsupported_clock_time',
                    'date': day.isoformat(),
                    'clock': clk,
                    'allowed_clocks': sorted(allowed_clocks),
                    'sentence': s,
                })
    return violations


def strip_unsupported_date_only_clocks(text, source_texts):
    """Non-destructively strip clock expressions leaked from inline/header metadata stamps
    (e.g., Hindsight `_prompt_time` `occurred_start=...T00:00Z` / `occurred_end=...T23:59Z` / `mentioned_at=...`)
    ONLY on dates proven strictly date-only in source prose (`allowed_clocks == []`).
    Cross-event prose clock borrows (not in metadata for that date) and conflicts on timed dates
    are NEVER auto-stripped so they remain confirmed violations requiring critic repair or HTTP 422."""
    viols = date_only_clock_violations(text, source_texts)
    if not viols or any(v['allowed_clocks'] for v in viols):
        return text, []
    meta_clocks_by_date = _extract_metadata_clocks_by_date(source_texts)
    for v in viols:
        day_obj = parse_date(v['date'])
        day_meta = meta_clocks_by_date.get(day_obj, set())
        alt_12h = f"{(int(v['clock'][:2]) + 12) % 24:02d}:{v['clock'][3:]}"
        if v['clock'] not in day_meta and alt_12h not in day_meta:
            return text, []

    repaired = text
    for v in viols:
        orig_s = v['sentence']
        new_s = re.sub(
            rf"({re.escape(v['date'])})T\d{{2}}:\d{{2}}(?::\d{{2}})?(?:Z|[+-]\d{{2}}:\d{{2}})",
            r"\1",
            orig_s,
        )
        new_s = re.sub(
            r"\s*\bat\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:UTC|GMT|Z|a\.?m\.?|p\.?m\.?))?\b",
            "",
            new_s,
            flags=re.I,
        )
        new_s = re.sub(
            r"\s*\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:UTC|GMT|Z|a\.?m\.?|p\.?m\.?)\b",
            "",
            new_s,
            flags=re.I,
        )
        new_s = re.sub(r"\s+([,.;:])", r"\1", new_s)
        new_s = re.sub(r"  +", " ", new_s).strip()
        if new_s and new_s != orig_s:
            repaired = repaired.replace(orig_s, new_s, 1)

    if repaired != text and not date_only_clock_violations(repaired, source_texts):
        return repaired, viols
    return text, []


def actor_source(source):
    claims, locations = set(), set()
    owner_subject = None
    owner = re.search(r'([^.;\n]+?) is owned by '+NAME, source)
    if owner:
        owner_subject = norm(owner[1])
    for sentence in sentences(source):
        if NONASSERTED.search(sentence):
            continue
        for pattern in (ACTIVE, PASSIVE):
            for m in pattern.finditer(sentence):
                actor, verb, obj, location = relation(m)
                if obj.lower() in ('it', 'its'):
                    continue
                if actor:
                    claims.add((actor, verb, obj, location))
                if verb == 'store':
                    locations.add((obj, location))
        if owner_subject:
            m = re.search(r'Its storage location is ([^.;\n]+)', sentence)
            if m:
                locations.add((owner_subject, m[1].strip()))
    return claims, locations


def parse_date(text):
    text = re.sub(r'^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+', '', text, flags=re.I)
    for fmt in ('%Y-%m-%d', '%d %B %Y', '%B %d, %Y', '%B %d %Y'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def temporal_source(source, anchor):
    reference = datetime.fromisoformat(anchor)
    if reference.utcoffset() is None:
        raise ValueError('An explicit anchor timezone is required')
    events = {}
    clean_source = strip_metadata_noise(source)
    for sentence in sentences(clean_source):
        if NONASSERTED.search(sentence):
            continue
        event = EVENT.search(sentence)
        if not event:
            continue
        dates = [parse_date(m.group()) for m in DATE.finditer(sentence)]
        if re.search(r'\byesterday\b', sentence, re.I):
            if reference.utcoffset() != timedelta(0):
                # Do not guess how a local calendar day maps to an explicit UTC clock.
                continue
            dates.append(reference.date() - timedelta(days=1))
        dates = set(d for d in dates if d is not None)
        if len(dates) != 1:
            continue
        utc_clocks = [_norm_hm(c) for c in re.findall(r'\b(\d{1,2}:\d{2}) UTC\b', sentence)]
        all_clocks = extract_prose_clocks(sentence)
        has_time_of_day = bool(all_clocks) or bool(ISO_STAMP.search(sentence)) or bool(
            re.search(r'\b(?:morning|afternoon|evening|noon|midnight)\b', sentence, re.I)
        )
        day = next(iter(dates))
        point = None
        if len(utc_clocks) == 1 and not re.search(r'\b(?:from|until|between)\b', sentence, re.I):
            try:
                point = datetime.fromisoformat(day.isoformat()+'T'+utc_clocks[0]+':00+00:00')
            except ValueError:
                pass
        key = (event['actor'], norm(event['object']))
        events.setdefault(key, set()).add((day, point, not has_time_of_day, tuple(sorted(set(all_clocks)))))
    return events


def _is_full_day_span(fact, day_iso):
    s = fact.get('occurred_start')
    e = fact.get('occurred_end')
    if not isinstance(s, str) or not isinstance(e, str):
        return False
    try:
        ds = datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc)
        de = datetime.fromisoformat(e.replace('Z', '+00:00')).astimezone(timezone.utc)
    except ValueError:
        return False
    return (
        ds.date().isoformat() == day_iso
        and de.date().isoformat() == day_iso
        and ds.strftime('%H:%M:%S') == '00:00:00'
        and de.strftime('%H:%M:%S') == '23:59:59'
    )


def inspect_fact(fact, source, anchor):
    """Report violations separately from inconclusive cases; never drop a fact."""
    issues, uncertain = [], []
    clean_source = strip_metadata_noise(source)
    claims, locations = actor_source(clean_source)
    own_pairs = ownership_source(clean_source)
    what = fact.get('what', '')
    for sentence in sentences(what):
        if NONASSERTED.search(sentence):
            continue
        for pattern in (ACTIVE, PASSIVE):
            for match in pattern.finditer(sentence):
                claim = relation(match)
                if claim[0] is None or claim in claims:
                    continue
                actor, verb, obj, location = claim
                alternatives = [x for x in claims if x[1:] == claim[1:]]
                if verb == 'store' and (obj, location) in locations and not alternatives:
                    issues.append(dict(kind='unsupported_actor', claim=claim,
                        old=match.group(), replacement=f'{match["object"]} is stored in {location}', actor=actor))
                elif len(alternatives) == 1:
                    correct = alternatives[0][0]
                    start = match.start('actor') - match.start()
                    end = match.end('actor') - match.start()
                    replacement = match.group()[:start]+correct+match.group()[end:]
                    issues.append(dict(kind='wrong_actor', claim=claim, old=match.group(),
                        replacement=replacement, actor=actor, corrected_actor=correct))
                else:
                    uncertain.append('Actor/action has no unambiguous source binding')
        for ow_pat in (ACTIVE_OWNS, PASSIVE_OWNED):
            for m in ow_pat.finditer(sentence):
                p_owner, p_owned = norm(m['owner']).casefold(), norm(m['owned']).casefold()
                for s_owner, s_owned, orig_owner, orig_owned in own_pairs:
                    if p_owner == s_owned and p_owned == s_owner and s_owner != s_owned:
                        issues.append(dict(
                            kind='reversed_ownership',
                            old=m.group(),
                            owner=orig_owner,
                            owned=orig_owned,
                        ))

    event = EVENT.search(what)
    if event:
        other_temporal = any((DATE.search(s) or PROSE_CLOCK.search(s) or re.search(r'\byesterday\b|\b\d{2}:\d{2}\b', s, re.I))
                             and not EVENT.search(s) for s in sentences(what))
        if (len(list(EVENT.finditer(what))) != 1 or DATE.search(event['object'])
                or other_temporal or re.search(r'\b(?:approved|rejected|shipped|dispatched)\b', what, re.I)):
            return dict(issues=issues, uncertain=uncertain+['Mixed event/date binding needs review'],
                        status='needs_repair' if issues else 'review')
        key = (event['actor'], norm(event['object']))
        choices = temporal_source(clean_source, anchor).get(key, set())
        if len(choices) != 1:
            uncertain.append('Event date has no unique source binding')
        else:
            day, point, date_only, src_clocks = next(iter(choices))
            day_iso = day.isoformat()
            full_day_ok = date_only and _is_full_day_span(fact, day_iso)
            wrong_date = []
            wrong_clock = []
            for field in ('what', 'when', 'occurred_start', 'occurred_end'):
                value = fact.get(field)
                if not isinstance(value, str):
                    continue
                stamps = list(ISO_STAMP.finditer(value))
                for stamp in stamps:
                    try:
                        instant = datetime.fromisoformat(stamp.group().replace('Z', '+00:00'))
                    except ValueError:
                        wrong_date.append(field)
                        continue
                    if point is not None and instant.astimezone(timezone.utc) != point:
                        wrong_date.append(field)
                    elif date_only:
                        if instant.date() != day and instant.astimezone(timezone.utc).date() != day:
                            wrong_date.append(field)
                        elif not (field in ('occurred_start', 'occurred_end') and full_day_ok):
                            wrong_clock.append(field)
                without_stamps = ISO_STAMP.sub('', value)
                if any(parse_date(m.group()) != day or (
                        re.match(r'(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)', m.group(), re.I)
                        and m.group().split(',')[0].split()[0].lower() != day.strftime('%A').lower())
                        for m in DATE.finditer(without_stamps)):
                    wrong_date.append(field)
                field_clocks = extract_prose_clocks(without_stamps)
                if point is not None:
                    if any(clock != point.strftime('%H:%M') for clock in field_clocks):
                        wrong_date.append(field)
                elif date_only and field_clocks:
                    wrong_clock.append(field)
                elif src_clocks and any(clock not in src_clocks for clock in field_clocks):
                    wrong_clock.append(field)
            if wrong_date:
                issues.append(dict(kind='wrong_event_date', fields=sorted(set(wrong_date)),
                                   day=day_iso, point=point.isoformat() if point else None, date_only=date_only))
            elif wrong_clock:
                issues.append(dict(kind='unsupported_clock_time', fields=sorted(set(wrong_clock)),
                                   day=day_iso, point=None, date_only=True))
    else:
        # Non-EVENT dated statements: still forbid borrowing a clock time onto a date-only source sentence
        clk_viols = date_only_clock_violations(what, [clean_source])
        if clk_viols:
            issues.append(dict(kind='unsupported_clock_time', fields=['what'],
                               day=clk_viols[0]['date'], point=None, date_only=True))

    return dict(issues=issues, uncertain=uncertain,
                status='needs_repair' if issues else 'review' if uncertain else 'no_detected_violation')


def _strip_prose_clocks(text):
    out = re.sub(
        r'\s+at\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:UTC|GMT|Z|a\.?m\.?|p\.?m\.?))?\b',
        '',
        text,
        flags=re.I,
    )
    out = re.sub(
        r'\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:UTC|GMT|a\.?m\.?|p\.?m\.?)\b',
        '',
        out,
        flags=re.I,
    )
    return re.sub(r'\s{2,}', ' ', out).strip()


def propose_fact_repair(fact, source, anchor):
    """Return a copy and an edit ledger; ambiguous cases remain byte-for-value unchanged."""
    audit = inspect_fact(fact, source, anchor)
    result = deepcopy(fact)
    changes = []
    if audit['uncertain']:
        return dict(fact=result, audit=audit, changes=[], unresolved=True)
    for issue in audit['issues']:
        if issue['kind'] in ('unsupported_actor', 'wrong_actor'):
            old, new = issue['old'], issue['replacement']
            if result['what'].count(old) != 1:
                return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
            result['what'] = result['what'].replace(old, new, 1)
            actor = issue['actor']
            # A person's name inside an object label is not a participant role.
            remaining_role = any(m['actor'] == actor for m in OWNERSHIP.finditer(result['what']))
            remaining_role = remaining_role or any(
                m['actor'] == actor for m in EVENT.finditer(result['what']))
            remaining_role = remaining_role or any(
                relation(m)[0] == actor for p in (ACTIVE, PASSIVE) for m in p.finditer(result['what']))
            if not remaining_role:
                if result.get('who') == actor:
                    result['who'] = issue.get('corrected_actor', 'N/A')
                if 'entities' in result:
                    entities = [issue.get('corrected_actor') if e == actor else e
                                for e in result['entities'] if e != actor or issue.get('corrected_actor')]
                    if issue.get('corrected_actor') and issue['corrected_actor'] not in entities:
                        entities.append(issue['corrected_actor'])
                    result['entities'] = list(dict.fromkeys(entities))
        elif issue['kind'] == 'unsupported_clock_time' and issue.get('date_only'):
            # Strip borrowed clock time while preserving date, actor, firmware, serial, and storage info.
            if len(sentences(result.get('what', ''))) > 1 and sum(
                1 for s in sentences(result.get('what', '')) if DATE.search(s) or PROSE_CLOCK.search(s)
            ) > 1:
                return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
            day_iso = issue['day']
            new_what = _strip_prose_clocks(ISO_STAMP.sub(day_iso, result.get('what', '')))
            result['what'] = new_what
            if isinstance(result.get('when'), str):
                cleaned_when = _strip_prose_clocks(ISO_STAMP.sub(day_iso, result['when']))
                result['when'] = cleaned_when if cleaned_when else day_iso
            if not _is_full_day_span(result, day_iso):
                if 'occurred_start' in result and result['occurred_start'] is not None:
                    result['occurred_start'] = None
                if 'occurred_end' in result and result['occurred_end'] is not None:
                    result['occurred_end'] = None
        elif issue['kind'] == 'reversed_ownership':
            return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
        else:
            if not issue.get('point') and not issue.get('date_only'):
                return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
            # Only the matching event fact is changed; other facts/dates are untouched.
            text = result['what']
            # Multiple datable events in one fact require finer binding.
            if len(list(EVENT.finditer(text))) != 1:
                return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
            if issue.get('date_only'):
                day_iso = issue['day']
                text = _strip_prose_clocks(ISO_STAMP.sub(day_iso, text))
                text = DATE.sub(day_iso, text)
                text = re.sub(r'\byesterday\b', 'on '+day_iso, text, flags=re.I)
                result['what'] = text
                result['when'] = day_iso
                result['fact_kind'] = 'event'
                if not _is_full_day_span(result, day_iso):
                    result['occurred_start'] = day_iso+'T00:00:00+00:00'
                    result['occurred_end'] = day_iso+'T23:59:59+00:00'
            else:
                text = ISO_STAMP.sub(issue['point'], text)
                text = DATE.sub(issue['day'], text)
                text = re.sub(r'\b\d{1,2}:\d{2}(?= UTC\b)',
                              datetime.fromisoformat(issue['point']).strftime('%H:%M'), text)
                text = re.sub(r'\byesterday\b', 'on '+issue['day'], text, flags=re.I)
                result.update(what=text, when=issue['point'], occurred_start=issue['point'],
                              occurred_end=issue['point'], fact_kind='event')
    for key in result:
        if result[key] != fact.get(key):
            changes.append(dict(field=key, before=fact.get(key), after=result[key]))
    check = inspect_fact(result, source, anchor)
    if check['issues'] or check['uncertain']:
        return dict(fact=deepcopy(fact), audit=audit, changes=[], unresolved=True)
    return dict(fact=result, audit=audit, changes=changes, unresolved=False)


def text_violations(text, source, anchor):
    # Native combined fact text carries dimensions after explicit separators.
    parts = text.split(' | ')
    fact = {'what': parts[0]}
    for part in parts[1:]:
        if part.startswith('When: '):
            fact['when'] = part[6:]
        elif not part.startswith(('Where: ', 'Involving: ')):
            fact['what'] += ' | '+part
    audit = inspect_fact(fact, source, anchor)
    errors = [x['kind'] for x in audit['issues']]
    # Legacy text-only single-event control, without a named event binding.
    if (len(re.findall(r'\byesterday\b', source, re.I)) == 1
            and not DATE.search(source) and not temporal_source(source, anchor)):
        day = datetime.fromisoformat(anchor).date() - timedelta(days=1)
        if any(parse_date(m.group()) != day for m in DATE.finditer(text)):
            errors.append('wrong_relative_date')
    return errors
