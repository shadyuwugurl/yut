"""JSON operations on the active worker's V17 store. Only committed evidence is visible."""
import inspect
import logging
import sqlite3

logger = logging.getLogger(__name__)

# Public operations are explicit. No method name supplied by a client is executed directly.
_METHODS = {
    "relations": "relation_history",
    "record_relation": "record_relation",
    "propose_procedure": "propose_procedure",
    "compile_procedure": "compile_procedure",
    "validate_procedure": "validate_procedure",
    "queue_validation": "queue_validation",
    "run_procedure": "run_procedure",
    "procedures": "procedures",
    "record_observation": "record_observation",
    "forecast": "forecast",
    "record_forecast": "record_forecast",
    "forecast_history": "forecast_history",
    "settle_forecast": "settle_forecast",
}
OPERATIONS = frozenset(_METHODS) | {"occurrences"}


def execute(manager, operation, payload):
    if manager is None or not manager.enabled:
        return {"status": 409, "error": "This model has no active V17 memory store"}
    if operation not in OPERATIONS:
        return {"status": 404, "error": "Unknown V17 memory operation"}
    if not isinstance(payload, dict):
        return {"status": 400, "error": "V17 memory requests require a JSON object"}
    try:
        if not manager.flush() or manager._background.last_error is not None:
            raise RuntimeError("The V17 memory writer could not commit the pending observations")
        bank = manager.rt.store
        if operation == "occurrences" and "event_ids" in payload:
            if set(payload) - {"event_ids", "as_of_revision"}:
                raise ValueError("event_ids may be combined with as_of_revision")
            ids = payload["event_ids"]
            if not isinstance(ids, list) or any(type(v) not in (str, int) for v in ids):
                raise ValueError("event_ids must be an array of sequence numbers or names")
            revision = payload.get("as_of_revision")
            if revision is None:
                revision = bank.current_revision()
            # The revision is pinned across all lookups, even if there are concurrent commits.
            rows = [bank.occurrence(v, as_of_revision=revision) for v in ids]
            result = {"items": [row for row in rows if row is not None], "revision": revision,
                      "exhausted": True, "next_after": None}
        else:
            name = "scan_occurrences" if operation == "occurrences" else _METHODS[operation]
            method = getattr(bank, name)
            inspect.signature(method).bind(**payload)
            result = method(**payload)
        return {"status": 200, "result": result}
    except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
        return {"status": 400, "error": str(exc)}
    except Exception:
        logger.exception("V17 memory operation %s failed", operation)
        return {"status": 500, "error": "V17 memory operation failed; see the worker log"}


def worker_response(responses):
    """Only rank zero executes the operation on the shared store."""
    results = [item for item in responses if item is not None]
    if len(results) != 1:
        return {"status": 503, "error": "V17 store worker is unavailable"}
    return results[0]


def validate_options(source, query):
    """Reject malformed structured metadata before it reaches the GPU worker's write queue."""
    def text(value, key):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a nonempty string")

    def integer(value, key):
        if type(value) is not int or not 0 <= value < (1 << 63):
            raise ValueError(f"{key} must be a nonnegative signed 64-bit integer")

    def conditions(value):
        import math
        if value is None:
            return
        if not isinstance(value, dict):
            raise ValueError("conditions must be an object")
        for key, item in value.items():
            text(key, "condition key")
            if item is not None and type(item) not in (str, bool, int, float):
                raise ValueError("condition values must be scalars")
            if type(item) is float and not math.isfinite(item):
                raise ValueError("condition values must be finite")

    observation = source.get("observation")
    if observation is not None:
        if not isinstance(observation, dict) or not {"trace", "state", "at_ns"} <= observation.keys():
            raise ValueError("observation requires trace, state and at_ns")
        if observation.keys() - {"trace", "state", "at_ns", "conditions"}:
            raise ValueError("unrecognized observation field")
        if source.get("continue_episode") is not None:
            raise ValueError("record a labeled observation on a fresh source occurrence")
        text(observation["trace"], "trace")
        if observation["state"] is not None:
            text(observation["state"], "state")
        integer(observation["at_ns"], "at_ns")
        conditions(observation.get("conditions"))
    procedure = query.get("procedure")
    if procedure is not None:
        if not isinstance(procedure, dict) or set(procedure) != {"name", "subject"}:
            raise ValueError("procedure requires name and subject")
        for key, value in procedure.items():
            text(value, key)
    forecast = query.get("forecast")
    if forecast is not None:
        if not isinstance(forecast, dict) or "state" not in forecast:
            raise ValueError("forecast requires state")
        if forecast.keys() - {"state", "conditions", "elapsed_ns", "horizon_ns", "as_of_revision", "as_of_ns", "inspect_conditions"}:
            raise ValueError("unrecognized forecast field")
        if forecast.get("inspect_conditions") is not None:
            fields = forecast["inspect_conditions"]
            if not isinstance(fields, list) or any(not isinstance(key, str) or not key.strip() for key in fields):
                raise ValueError("inspect_conditions requires a list of condition names")
        text(forecast["state"], "state")
        for key in ("elapsed_ns", "horizon_ns", "as_of_revision", "as_of_ns"):
            if forecast.get(key) is not None:
                integer(forecast[key], key)
        conditions(forecast.get("conditions"))
