"""Parser for the JS-derived brokerage candidate accepted by one live smoke."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import json
import re
from typing import Any

from fintr.data.models import LiveBrokerageRow, LiveBrokeragesResponse
from fintr.data.parsers.common import (
    FieldTypeError,
    MarketDataParseError,
    MissingFieldError,
    json_kind,
    require_event,
    require_field,
    require_mapping,
)


MAX_EMBEDDED_JSON_CHARS = 65_536
# Native-array bound. The string encoding is bounded at 65_536 characters; the
# shortest valid row, {"code":"","title":"","short_title":""}, is 40 characters,
# so that bound admits at most 1_638 rows. 2_048 keeps the two encodings
# equivalent in practice without inventing a provider size limit.
MAX_NATIVE_ARRAY_ROWS = 2_048
_SHAPE_KEYS = ("data", "results", "date")
_ROW_KEYS = ("code", "title", "short_title")
_EXTRA_KEY_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
_MAX_EXTRA_KEYS = 12
_NO_EMBEDDED = object()
_INVALID_JSON = object()
_OVERSIZE = object()


def _shape_kind(value: Any) -> str:
    kind = json_kind(value)
    return kind if kind in {
        "array", "object", "string", "number", "boolean", "null",
    } else "unknown"


def _object_shape_for(
    path: str, value: Mapping[str, Any], keys: tuple[str, ...],
) -> str:
    fields = ",".join(
        f"{key}:{'missing' if key not in value else _shape_kind(value[key])}"
        for key in keys
    )
    return f"{path}=object{{{fields}}}"


def _object_shape(path: str, value: Mapping[str, Any]) -> str:
    return _object_shape_for(path, value, _SHAPE_KEYS)


def _row_shape(index: int, row: Any) -> tuple[str, ...]:
    """Kinds only for one native-array row; extra key names are allowlisted.

    Expected keys report ``key:kind|missing``. Unexpected keys report their name
    only when it looks like a schema identifier (short lowercase snake_case),
    at most ``_MAX_EXTRA_KEYS`` of them, so a changed row schema is diagnosable
    without a data-like key or any value ever being echoed.
    """

    path = f"event.data.data[{index}]"
    if not isinstance(row, Mapping):
        return (f"{path}={_shape_kind(row)}",)
    lines = [_object_shape_for(path, row, _ROW_KEYS)]
    extra = [key for key in row if key not in _ROW_KEYS]
    if extra:
        named = [
            f"{key}:{_shape_kind(row[key])}"
            for key in extra
            if isinstance(key, str) and _EXTRA_KEY_NAME.fullmatch(key)
        ][:_MAX_EXTRA_KEYS]
        hidden = len(extra) - len(named)
        parts = named + ([f"other_keys:{min(hidden, 99)}"] if hidden else [])
        lines.append(f"{path}.extra_keys={','.join(parts)}")
    return tuple(lines)


def _row_is_valid(row: Any) -> bool:
    return isinstance(row, Mapping) and all(
        isinstance(row.get(key), str) for key in _ROW_KEYS
    )


def _native_array_shape(rows: list[Any]) -> tuple[str, ...]:
    """First row and first invalid row (if different); bounded, kinds only."""

    summary = [f"event.data.data.length={min(len(rows), MAX_NATIVE_ARRAY_ROWS + 1)}"]
    if len(rows) > MAX_NATIVE_ARRAY_ROWS:
        summary.append("event.data.data=oversize")
        return tuple(summary)
    if not rows:
        return tuple(summary)
    summary.extend(_row_shape(0, rows[0]))
    for index, row in enumerate(rows):
        if not _row_is_valid(row):
            if index != 0:
                summary.extend(_row_shape(index, row))
            break
    return tuple(summary)


def brokerage_shape_summary(
    event: Any,
    *,
    embedded_json: Any = _NO_EMBEDDED,
) -> tuple[str, ...]:
    """Return allowlisted kinds only; ``embedded_json`` must already be decoded."""

    if not isinstance(event, Mapping):
        return (f"event={_shape_kind(event)}",)
    if "data" not in event:
        return ("event.data=missing",)
    envelope = event["data"]
    if not isinstance(envelope, Mapping):
        return (f"event.data={_shape_kind(envelope)}",)

    summary = [_object_shape("event.data", envelope)]
    if "data" not in envelope:
        summary.append("event.data.data=missing")
        return tuple(summary)

    payload = envelope["data"]
    if isinstance(payload, list):
        summary.append("event.data.data=array")
        summary.extend(_native_array_shape(payload))
        return tuple(summary)
    if not isinstance(payload, str):
        if isinstance(payload, Mapping):
            summary.append(_object_shape("event.data.data", payload))
        else:
            summary.append(f"event.data.data={_shape_kind(payload)}")
        return tuple(summary)

    summary.append("event.data.data=string")
    if embedded_json is _NO_EMBEDDED:
        return tuple(summary)
    if embedded_json is _INVALID_JSON:
        summary.append("event.data.data_json=invalid_json")
    elif embedded_json is _OVERSIZE:
        summary.append("event.data.data_json=oversize")
    elif isinstance(embedded_json, Mapping):
        summary.append(_object_shape("event.data.data_json", embedded_json))
    else:
        summary.append(f"event.data.data_json={_shape_kind(embedded_json)}")
    return tuple(summary)


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _raise_field_type(
    message: str,
    *,
    path: str,
    expected: str,
    actual: str,
    reason: str | None = None,
) -> None:
    raise FieldTypeError(
        message,
        field_path=path,
        expected_kind=expected,
        actual_kind=actual,
        reason=reason,
    )


def _text_field(row: Mapping[str, Any], key: str, path: str) -> str:
    field_path = f"{path}.{key}"
    if key not in row:
        raise MissingFieldError(
            f"{field_path}: required field is missing",
            field_path=field_path,
            expected_kind="present",
            actual_kind="missing_or_null",
        )
    value = row[key]
    if not isinstance(value, str):
        _raise_field_type(
            f"{field_path}: expected string, got {json_kind(value)}",
            path=field_path,
            expected="string",
            actual=json_kind(value),
        )
    return value


def _parse_rows(raw_rows: list[Any], base_path: str) -> tuple[LiveBrokerageRow, ...]:
    rows: list[LiveBrokerageRow] = []
    for index, raw_row in enumerate(raw_rows):
        row_path = f"{base_path}[{index}]"
        row = require_mapping(raw_row, row_path)
        rows.append(LiveBrokerageRow(
            code=_text_field(row, "code", row_path),
            title=_text_field(row, "title", row_path),
            short_title=_text_field(row, "short_title", row_path),
        ))
    return tuple(rows)


def parse_live_brokerages_data(event: Any) -> LiveBrokeragesResponse:
    """Validate rows from an embedded JSON string or a native JSON array.

    ``event.data.data`` was an embedded JSON string until 2026-10-16 and a
    native array on 2026-12-12; ``payload_encoding`` records which was seen.
    Both are bounded and every row is checked identically.
    """

    embedded_json: Any = _NO_EMBEDDED
    try:
        root = require_event(event, {"get_brokerages", "brokerages_data"})
        envelope = require_mapping(
            require_field(root, "data", "event"), "event.data"
        )
        payload_text = require_field(envelope, "data", "event.data")
        if isinstance(payload_text, list):
            # Native JSON array (observed live 2026-12-12); the string path
            # below is unchanged.
            if len(payload_text) > MAX_NATIVE_ARRAY_ROWS:
                _raise_field_type(
                    "event.data.data: native array exceeds the row bound",
                    path="event.data.data",
                    expected="array",
                    actual="array",
                    reason="oversize",
                )
            return LiveBrokeragesResponse(
                rows=_parse_rows(payload_text, "event.data.data"),
                payload_encoding="native_array",
            )
        if not isinstance(payload_text, str):
            _raise_field_type(
                "event.data.data: expected an array or an embedded JSON string, "
                f"got {json_kind(payload_text)}",
                path="event.data.data",
                expected="array",
                actual=json_kind(payload_text),
                reason="unsupported_payload_encoding",
            )
        if len(payload_text) > MAX_EMBEDDED_JSON_CHARS:
            embedded_json = _OVERSIZE
            _raise_field_type(
                "event.data.data: embedded JSON exceeds the diagnostic size bound",
                path="event.data.data_json",
                expected="array",
                actual="string",
                reason="oversize",
            )
        try:
            embedded_json = json.loads(
                payload_text,
                parse_float=Decimal,
                parse_constant=_reject_json_constant,
            )
        except (ValueError, RecursionError):
            embedded_json = _INVALID_JSON
            _raise_field_type(
                "event.data.data: embedded JSON is invalid",
                path="event.data.data_json",
                expected="array",
                actual="string",
                reason="invalid_json",
            )
        if not isinstance(embedded_json, list):
            _raise_field_type(
                "event.data.data: expected a JSON array",
                path="event.data.data_json",
                expected="array",
                actual=json_kind(embedded_json),
                reason="wrong_top_level_type",
            )

        return LiveBrokeragesResponse(
            rows=_parse_rows(embedded_json, "event.data.data_json"),
            payload_encoding="embedded_json_string",
        )
    except MarketDataParseError as exc:
        # This summary is made from the already-decoded value; never parse it again.
        exc.shape_summary = brokerage_shape_summary(
            event, embedded_json=embedded_json
        )
        raise
