"""JSON-compatible feature flag state encoding and validation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ._records import ChangeEntry, FlagStats
from ._validation import validate_flag_key_text
from .errors import FlagStateError, FlagValidationError
from .models import Flag

STATE_SCHEMA_VERSION = 1
STATE_FORMAT = "flowforge.feature_flags"


def decode_state(payload: object) -> Mapping[str, Any]:
    """Decode JSON text or accept an already-decoded state mapping."""

    if isinstance(payload, (str, bytes, bytearray)):
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise FlagStateError(
                "Feature flag state is not valid JSON",
                reason="invalid_json",
            ) from exc
    elif isinstance(payload, Mapping):
        parsed = payload
    else:
        raise FlagStateError(
            "Feature flag state must be a mapping or JSON string",
            reason="invalid_type",
        )
    if not isinstance(parsed, Mapping):
        raise FlagStateError(
            "Feature flag state root must be an object",
            reason="invalid_root",
        )
    return parsed


def _parse_flags(raw_flags: object) -> dict[str, Flag]:
    if not isinstance(raw_flags, list):
        raise FlagStateError(
            "Feature flag state must contain a flags list",
            reason="invalid_flags",
            field="flags",
        )
    flags: dict[str, Flag] = {}
    for index, raw in enumerate(raw_flags):
        if not isinstance(raw, Mapping):
            raise FlagStateError(
                f"Flag at index {index} must be an object",
                reason="invalid_flag",
                field="flags",
            )
        try:
            flag = Flag.from_dict(raw)
        except FlagValidationError as exc:
            raise FlagStateError(
                f"Invalid flag at index {index}: {exc}",
                reason="invalid_flag",
                field="flags",
                details={"index": index, "cause_reason": exc.reason},
            ) from exc
        if flag.key in flags:
            raise FlagStateError(
                f"Duplicate flag key {flag.key!r}",
                reason="duplicate_flag",
                field="flags",
            )
        flags[flag.key] = flag
    return flags


def _parse_history(raw_history: object) -> tuple[ChangeEntry, ...]:
    if not isinstance(raw_history, list):
        raise FlagStateError(
            "Feature flag state must contain a history list",
            reason="invalid_history",
            field="history",
        )
    return tuple(ChangeEntry.from_dict(item) for item in raw_history)


def _parse_counters(raw: object, *, field_name: str) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        raise FlagStateError(
            f"{field_name} must be a mapping",
            reason="invalid_stats",
            field="stats",
        )
    result: dict[str, int] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise FlagStateError(
                f"{field_name} keys must be strings",
                reason="invalid_stats",
                field="stats",
            )
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise FlagStateError(
                f"{field_name} values must be non-negative integers",
                reason="invalid_stats",
                field="stats",
            )
        result[key] = value
    return result


def _parse_stats(raw_stats: object) -> dict[str, Any]:
    if not isinstance(raw_stats, Mapping):
        raise FlagStateError(
            "Feature flag state stats must be an object",
            reason="invalid_stats",
            field="stats",
        )
    allowed = {
        "evaluations", "total", "by_flag", "by_variant", "by_reason",
        "flag_count", "flags", "history_entries", "history_size",
    }
    unknown = sorted(set(raw_stats) - allowed)
    if unknown:
        raise FlagStateError(
            f"Unknown stats field {unknown[0]!r}",
            reason="unknown_field",
            field="stats",
        )
    evaluations = raw_stats.get("evaluations", raw_stats.get("total", 0))
    if isinstance(evaluations, bool) or not isinstance(evaluations, int) or evaluations < 0:
        raise FlagStateError(
            "stats.evaluations must be a non-negative integer",
            reason="invalid_stats",
            field="stats",
        )
    return {
        "evaluations": evaluations,
        "by_flag": _parse_counters(raw_stats.get("by_flag", {}), field_name="by_flag"),
        "by_variant": _parse_counters(
            raw_stats.get("by_variant", {}), field_name="by_variant"
        ),
        "by_reason": _parse_counters(
            raw_stats.get("by_reason", {}), field_name="by_reason"
        ),
    }


def parse_state(
    payload: Mapping[str, Any] | str | bytes | bytearray,
) -> tuple[dict[str, Flag], tuple[ChangeEntry, ...], dict[str, Any]]:
    """Validate and parse complete feature flag state."""

    parsed = decode_state(payload)
    allowed = {"format", "schema_version", "flags", "history", "stats"}
    unknown = sorted(set(parsed) - allowed)
    if unknown:
        raise FlagStateError(
            f"Unknown state field {unknown[0]!r}",
            reason="unknown_field",
        )
    if "format" in parsed and parsed["format"] != STATE_FORMAT:
        raise FlagStateError(
            "Unsupported feature flag state format",
            reason="unsupported_format",
            field="format",
        )
    version = parsed.get("schema_version", STATE_SCHEMA_VERSION)
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != STATE_SCHEMA_VERSION
    ):
        raise FlagStateError(
            "Unsupported feature flag state schema version",
            reason="unsupported_version",
            field="schema_version",
        )
    flags = _parse_flags(parsed.get("flags"))
    history = _parse_history(parsed.get("history", []))
    for entry in history:
        try:
            validate_flag_key_text(entry.flag_key)
        except FlagValidationError as exc:
            raise FlagStateError(
                f"History references invalid flag key {entry.flag_key!r}",
                reason="invalid_history",
                field="history",
            ) from exc
    stats = _parse_stats(parsed.get("stats", {}))
    return flags, history, stats


def build_state(
    flags: Mapping[str, Flag],
    history: tuple[ChangeEntry, ...],
    stats: FlagStats,
) -> dict[str, Any]:
    """Build canonical JSON-compatible feature flag state."""

    return {
        "format": STATE_FORMAT,
        "schema_version": STATE_SCHEMA_VERSION,
        "flags": [flags[key].to_dict() for key in sorted(flags)],
        "history": [entry.to_dict() for entry in history],
        "stats": {
            "evaluations": stats.evaluations,
            "by_flag": dict(stats.by_flag),
            "by_variant": dict(stats.by_variant),
            "by_reason": dict(stats.by_reason),
        },
    }


__all__ = [
    "STATE_FORMAT",
    "STATE_SCHEMA_VERSION",
    "build_state",
    "decode_state",
    "parse_state",
]
