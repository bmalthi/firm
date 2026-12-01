"""The one decoder and emitter of untrusted JSON, for the host and the guest alike.

Untrusted JSON is anything a role can shape: role-written logs, child-process output,
rollout files, the bodies roles post, a model's answers, a guest controller's or a Mac
station helper's replies and remote services' replies. It is decoded only by
``json_value``, ``json_prefix`` or ``json_objects`` and read only through the typed
accessors after them.

Both packages import this module on the host; inside the role VM it is staged as
``strict-json`` beside the guest scripts and loaded by path. So it imports only the
standard library, never another module of either package.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator

# Lines longer than this are not read; nesting and integer literals are bounded far
# above any real provider event and far below what the interpreter can decode or
# re-encode.
MAX_JSON_LINE_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_JSON_INTEGER_DIGITS = 1000


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _bounded_integer(literal: str) -> int:
    if len(literal) > MAX_JSON_INTEGER_DIGITS:
        raise ValueError("JSON integer too long")
    return int(literal)


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _no_constant(name: str) -> object:
    raise ValueError(f"non-finite JSON number {name}")


def _depth(value: object) -> int:
    """How many containers deep ``value`` nests, walked without recursion."""
    deepest = 0
    pending = [(value, 1)] if isinstance(value, (dict, list)) else []
    while pending:
        item, depth = pending.pop()
        deepest = max(deepest, depth)
        children = item.values() if isinstance(item, dict) else item
        pending.extend(
            (child, depth + 1) for child in children if isinstance(child, (dict, list))
        )
    return deepest


def _decoded(decode) -> tuple[object, int]:
    """Run one decode with ``json_value``'s rules; its refusals raise ValueError only."""
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_object,
        parse_int=_bounded_integer,
        parse_float=_finite_float,
        parse_constant=_no_constant,
    )
    try:
        value, end = decode(decoder)
    except RecursionError:
        raise ValueError("JSON nests too deeply") from None
    if _depth(value) > MAX_JSON_DEPTH:
        raise ValueError("JSON nests too deeply")
    return value, end


def json_value(data: bytes | bytearray | str) -> object:
    """Decode one untrusted JSON document; any content it refuses raises ValueError only.

    Invalid UTF-8 becomes U+FFFD. Duplicate keys, NaN and Infinity, a number that
    overflows to infinity, an integer literal over ``MAX_JSON_INTEGER_DIGITS`` and
    nesting deeper than ``MAX_JSON_DEPTH`` are refused.
    """
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", errors="replace")
    if not isinstance(data, str):
        raise TypeError("JSON must be bytes or str")
    return _decoded(lambda decoder: (decoder.decode(data), len(data)))[0]


def json_prefix(text: str, start: int) -> tuple[object, int]:
    """The untrusted JSON value that begins at ``text[start]`` and the index after it.

    For a value inside prose, such as a model's answer. The rules and the one
    refusal, ValueError, are ``json_value``'s; text after the value is not read.
    """
    if not isinstance(text, str):
        raise TypeError("JSON must be str")
    return _decoded(lambda decoder: decoder.raw_decode(text, start))


def json_object(line: bytes | bytearray | str) -> dict | None:
    """One NDJSON line as a validated JSON object, or None when it is not one."""
    if len(line) > MAX_JSON_LINE_BYTES:
        return None
    try:
        value = json_value(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def json_objects(data: bytes | str) -> Iterator[tuple[int, dict]]:
    """Yield ``(line_index, object)`` for each line of ``data`` that is a JSON object.

    Lines are split on ``\\n`` only: ``str.splitlines`` also breaks on U+2028, U+2029
    and U+0085, which providers emit raw inside JSON strings. The index counts every
    raw line, blank or not, so identifiers derived from it stay stable. Any other line
    is skipped; nothing in ``data`` can make this raise.
    """
    if not isinstance(data, (bytes, str)):
        raise TypeError("NDJSON must be bytes or str")
    for index, line in enumerate(data.split(b"\n" if isinstance(data, bytes) else "\n")):
        event = json_object(line)
        if event is not None:
            yield index, event


def json_text(value: object) -> str:
    """``value`` as one compact JSON line; NaN and Infinity raise ValueError, never print."""
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _member(value: object, key: str) -> object:
    return value.get(key) if isinstance(value, dict) else None


def text(value: object, key: str) -> str | None:
    """``value[key]`` when ``value`` is an object and that member is well-formed text."""
    item = _member(value, key)
    if not isinstance(item, str):
        return None
    try:
        item.encode("utf-8")
    except UnicodeEncodeError:  # A lone surrogate escape such as "\\ud800".
        return None
    return item


def integer(value: object, key: str, bound: int) -> int | None:
    """``value[key]`` when it is an integer from 0 to ``bound``; booleans are not integers."""
    item = _member(value, key)
    return item if type(item) is int and 0 <= item <= bound else None


def number(value: object, key: str) -> float | None:
    """``value[key]`` as a finite float when it is a JSON number; booleans are not numbers."""
    item = _member(value, key)
    if type(item) not in (int, float):
        return None
    try:
        result = float(item)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def flag(value: object, key: str) -> bool | None:
    """``value[key]`` when it is a JSON boolean."""
    item = _member(value, key)
    return item if isinstance(item, bool) else None


def mapping(value: object, key: str) -> dict | None:
    """``value[key]`` when it is a JSON object."""
    item = _member(value, key)
    return item if isinstance(item, dict) else None


def objects(value: object, key: str) -> list[dict]:
    """The JSON objects in the list ``value[key]``; anything else in it is skipped."""
    item = _member(value, key)
    return [entry for entry in item if isinstance(entry, dict)] if isinstance(item, list) else []
