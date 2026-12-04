"""Preserve caller JSON Schema and validate uncoerced data in scratch engines.

Pydantic is an interface carrier for existing providers, not a lossy schema
compiler. Original JSON Schema is authoritative. No defaults, data repair,
network reference resolution, or false/zero/null conversion is performed.
"""
from copy import deepcopy
import json
from typing import Any
from jsonschema import validators
from referencing import Registry
from pydantic import RootModel, model_validator


def _validator(schema):
    def inspect(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {'$ref', '$dynamicRef', '$recursiveRef'} and isinstance(value, str) and not value.startswith('#'):
                    raise ValueError('External schema references are unsupported in this scratch contract')
                inspect(value)
        elif isinstance(node, list):
            for value in node:
                inspect(value)
    inspect(schema)
    cls = validators.validator_for(schema, default=None) if '$schema' in schema else validators.Draft202012Validator
    if cls is None:
        raise ValueError('Unsupported JSON Schema dialect')
    try:
        cls.check_schema(schema)
    except Exception:
        raise ValueError('Invalid JSON Schema') from None
    return cls(schema, registry=Registry())


def _validate(validator, value):
    # JSON itself excludes NaN/Infinity; reject before the JSON Schema type check.
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, TypeError):
        raise ValueError('Provider output is not a finite JSON value') from None
    try:
        error = next(validator.iter_errors(value), None)
    except Exception:
        raise ValueError('Schema reference could not be resolved locally') from None
    if error:
        # Do not place provider output values into exception/log messages.
        raise ValueError(f'Provider output violates JSON Schema keyword {error.validator}')
    return value


def validate_output(schema, value):
    return _validate(_validator(deepcopy(schema)), value)


def validate_schema(schema):
    _validator(deepcopy(schema))


def parse_output(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON object key')
            result[key] = value
        return result

    def nonfinite(_):
        raise ValueError('Nonfinite JSON number')

    return json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite)


def schema_model(schema, name='StructuredResponse'):
    frozen = deepcopy(schema)
    validator = _validator(frozen)

    class SchemaResponse(RootModel[Any]):
        @classmethod
        def model_json_schema(cls, *args, **kwargs):
            return deepcopy(frozen)

        @model_validator(mode='before')
        @classmethod
        def original_contract(cls, value):
            return _validate(validator, value)

    SchemaResponse.__name__ = name
    SchemaResponse.__qualname__ = name
    return SchemaResponse
