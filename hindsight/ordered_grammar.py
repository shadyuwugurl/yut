"""Training-informed JSON serialization orders; no values or schema rules change.

Experimental offline candidate. The original schema order remains an alternative.
Additional alternatives use complete property orders observed in training only.
Each alternative is compiled with any_order=False, preserving that compiler's
required-key/uniqueness constraints. Exact post-validation is still required.
"""
from collections import Counter, defaultdict
from copy import deepcopy
import json


def learn_orders(training_rows):
    orders = defaultdict(Counter)

    def visit(value):
        if isinstance(value, dict):
            if value:
                orders[tuple(sorted(value))][tuple(value)] += 1
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for row in training_rows:
        if row['split'] != 'train':
            raise ValueError('Order learning accepts training rows only')
        if row['response_schema'] is not None:
            visit(json.loads(row['messages'][-1]['content']))
    return [{'keys': list(keys), 'orders': [list(order) for order, _ in
             sorted(counts.items(), key=lambda item: (-item[1], item[0]))]}
            for keys, counts in sorted(orders.items())]


def schema_variants(schema, profile):
    """Original plus global order lanes; never a Cartesian expansion of objects.

Unseen property sets retain the caller's order. Within a lane, every matching
property set uses the same observed order. This offers a finite set of legal
serializations, not arbitrary permutations. Profile validation fails closed.
"""
    lookup = {}
    for entry in profile:
        keys, orders = entry['keys'], entry['orders']
        if (not keys or any(not isinstance(key, str) for key in keys)
                or keys != sorted(set(keys)) or not orders
                or any(not isinstance(order, list) or sorted(order) != keys for order in orders)
                or tuple(keys) in lookup):
            raise ValueError('Invalid property-order profile')
        lookup[tuple(keys)] = orders

    def reorder(node, lane):
        if isinstance(node, list):
            return [reorder(child, lane) for child in node]
        if not isinstance(node, dict):
            return node
        result = {key: reorder(child, lane) for key, child in node.items()}
        properties = result.get('properties')
        if isinstance(properties, dict):
            choices = lookup.get(tuple(sorted(properties)))
            if choices:
                order = choices[min(lane, len(choices) - 1)]
                result['properties'] = {key: properties[key] for key in order}
        return result

    variants = [deepcopy(schema)]
    encoded = {json.dumps(schema)}
    for lane in range(max((len(orders) for orders in lookup.values()), default=0)):
        candidate = reorder(schema, lane)
        if candidate != schema:
            raise AssertionError('Reordering changed JSON Schema values')
        key = json.dumps(candidate)
        if key not in encoded:
            variants.append(candidate)
            encoded.add(key)
    return variants


def compile_ordered_union(compiler, schema, profile, *, max_whitespace_cnt=None):
    """Compile frozen order lanes with an optional structural whitespace bound.

    None retains XGrammar's unlimited default. The bound applies between JSON
    elements, never to whitespace contained in string values.
    """
    if max_whitespace_cnt is not None and (
            type(max_whitespace_cnt) is not int or max_whitespace_cnt <= 0):
        raise ValueError('max_whitespace_cnt must be a positive integer or None')
    import xgrammar as xgr
    grammars = [xgr.Grammar.from_json_schema(candidate, strict_mode=False,
                                            any_order=False, max_whitespace_cnt=max_whitespace_cnt)
                for candidate in schema_variants(schema, profile)]
    return compiler.compile_grammar(grammars[0] if len(grammars) == 1
                                    else xgr.Grammar.union(*grammars))
