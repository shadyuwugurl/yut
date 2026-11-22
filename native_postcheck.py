"""Deterministic post-checks for V14's native retraction output; standard library only.

V14 can retain withdrawn claims and delete true content. These narrow output
repairs cannot correct its semantic decisions and are not a content-safety
guarantee. They run before native parsing:

1. Tag inference: an operation missing ``op`` or ``section_id`` gets it only when
   its other keys determine it unambiguously; otherwise it stays for native
   validation, preserving rejection of an invalid batch.
2. Copy stripping: in a replacement, a sentence (or table/list line) that is not
   present anywhere in the original block but appears verbatim in an untouched
   block is removed. Ambiguous multi-edit targets are left alone. A replacement
   left empty becomes ``remove_block``. This remains a lexical heuristic.
3. Empty sections: removals that would leave a section with no blocks become a
   single ``remove_section`` only when the section has no other kind of edit.

It never adds content, never decides what is retracted and never edits a block
the model did not touch. It changes native output handling, so any use is a
system configuration, not a model improvement. Unparseable output is left alone.
"""
from __future__ import annotations

from copy import deepcopy
from collections import Counter
import json
import re

_SENTENCE = re.compile(r'(?<=[.!?])\s+')
_SHAPES = {frozenset({'section_id', 'block_id', 'text'}): 'replace_block',
           frozenset({'section_id', 'block_id'}): 'remove_block',
           frozenset({'section_id', 'blocks'}): 'replace_section_blocks',
           frozenset({'section_id'}): 'remove_section'}


def _units(text: str) -> list[str]:
    if '\n' in text:
        return [line for line in text.split('\n') if line.strip()]
    return [part.strip() for part in _SENTENCE.split(text.strip()) if part.strip()]


def _norm(unit: str) -> str:
    return ' '.join(unit.split()).rstrip('.;').lower()


def lenient_operations(text: str) -> list | None:
    """Operations as JSON parsing reads them (a repeated key keeps its last value)."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get('operations'), list):
        return None
    if not all(isinstance(op, dict) for op in value['operations']):
        return None
    return value['operations']


def infer_tags(document: dict, operations: list, audit: list) -> list:
    owner = {b['id']: s['id'] for s in document['sections'] for b in s['blocks']}
    result = []
    for original in operations:
        op = dict(original)
        if 'section_id' not in op and op.get('block_id') in owner:
            op['section_id'] = owner[op['block_id']]
            audit.append({'rule': 'infer_section_id', 'block_id': op['block_id']})
        if 'op' not in op:
            shape = _SHAPES.get(frozenset(op))
            if shape is None:
                audit.append({'rule': 'uninferable_left_alone', 'keys': sorted(op)})
                result.append(op)
                continue
            op['op'] = shape
            audit.append({'rule': 'infer_op', 'op': shape, 'block_id': op.get('block_id')})
        result.append(op)
    return result


def strip_copies(document: dict, operations: list, audit: list) -> list:
    texts = {(s['id'], b['id']): b['text'] for s in document['sections'] for b in s['blocks']}
    touched = Counter((op.get('section_id'), op.get('block_id')) for op in operations)
    changed_sections = {op.get('section_id') for op in operations
                        if op.get('op') in ('remove_section', 'replace_section_blocks')}
    result = []
    for op in operations:
        key = (op.get('section_id'), op.get('block_id'))
        if op.get('op') != 'replace_block' or key not in texts or not isinstance(op.get('text'), str):
            result.append(op)
            continue
        if touched[key] != 1 or key[0] in changed_sections:
            result.append(op)
            continue
        own = {_norm(u) for u in _units(texts[key])}
        original_text = ' '.join(texts[key].split())
        elsewhere = {u for other, text in texts.items()
                     if other not in touched and other[0] not in changed_sections
                     for u in _units(text)}
        units = _units(op['text'])
        kept = [u for u in units if ' '.join(u.split()) in original_text
                or _norm(u) in own or u not in elsewhere]
        if len(kept) == len(units):
            result.append(op)
            continue
        removed = [u for u in units if u not in kept]
        audit.append({'rule': 'strip_copied', 'block_id': op['block_id'], 'removed': removed})
        original_lines = texts[key].split('\n')
        header = original_lines[:2] if len(original_lines) > 1 and original_lines[0].lstrip().startswith('|') else []
        if all(u in header for u in kept):  # nothing, or only a table header, is left
            result.append({'op': 'remove_block', 'section_id': op['section_id'], 'block_id': op['block_id']})
        else:
            text = ('\n'.join(line for line in op['text'].split('\n') if line not in removed)
                    if '\n' in op['text'] else ' '.join(kept))
            result.append({**op, 'text': text})
    return result


def empty_sections(document: dict, operations: list, audit: list) -> list:
    remaining = {s['id']: [b['id'] for b in s['blocks']] for s in document['sections']}
    other_edits = {op.get('section_id') for op in operations if op.get('op') != 'remove_block'}
    for op in operations:
        if op.get('op') == 'remove_block' and op.get('block_id') in remaining.get(op.get('section_id'), []):
            remaining[op['section_id']].remove(op['block_id'])
    emptied = [sid for sid, blocks in remaining.items() if not blocks and sid not in other_edits]
    if not emptied:
        return operations
    result, placed = [], set()
    for op in operations:
        sid = op.get('section_id')
        if sid in emptied and op.get('op') in ('remove_block', 'replace_block'):
            if sid not in placed:
                result.append({'op': 'remove_section', 'section_id': sid})
                placed.add(sid)
                audit.append({'rule': 'empty_section_to_remove_section', 'section_id': sid})
            continue
        result.append(op)
    return result


def postcheck(document: dict, text: str) -> tuple[str | None, list]:
    """Checked operations JSON for the native parser, or None to leave the output untouched."""
    audit = []
    operations = lenient_operations(text)
    if operations is None:
        return None, [{'rule': 'unparseable_left_alone'}]
    operations = infer_tags(document, operations, audit)
    operations = strip_copies(document, operations, audit)
    operations = empty_sections(document, operations, audit)
    return json.dumps({'operations': operations}, ensure_ascii=False), audit


def apply_simple(document: dict, operations: list) -> dict:
    """Reference applier for remove_section/remove_block/replace_block (tests only)."""
    result = deepcopy(document)
    for op in operations:
        if op['op'] == 'remove_section':
            result['sections'] = [s for s in result['sections'] if s['id'] != op['section_id']]
            continue
        for section in result['sections']:
            if section['id'] != op['section_id']:
                continue
            if op['op'] == 'remove_block':
                section['blocks'] = [b for b in section['blocks'] if b['id'] != op['block_id']]
            elif op['op'] == 'replace_block':
                for block in section['blocks']:
                    if block['id'] == op['block_id']:
                        block['text'] = op['text']
    return result
