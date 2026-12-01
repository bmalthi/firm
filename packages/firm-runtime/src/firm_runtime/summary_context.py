"""Bounded context selection: which source messages a summary reads, within fixed budgets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .store import encoded, utc_iso

MAX_CONTEXT_MESSAGES = 50
MAX_CONTEXT_BYTES = 64 * 1024


@dataclass(frozen=True)
class ContextSnapshot:
    conversation_id: str
    messages: tuple[dict[str, Any], ...]
    source_message_ids: tuple[str, ...]
    omissions: tuple[dict[str, str], ...]
    input_bytes: int
    matching_count: int

    def prompt(self) -> str:
        """Render bounded source data; the provider supplies standing task instructions."""
        sources = "\n".join(encoded(message) for message in self.messages)
        return "SOURCE ENVELOPES (chronological JSON):\n" + sources + "\n"


def _model_facing(envelope: dict[str, Any]) -> dict[str, Any]:
    """Present stored epoch seconds as dates a model reads correctly, hiding internal IDs.

    Models misread raw epoch floats (1789604683.1 became the year 2789). Stored
    values and ordering stay epoch floats; only the rendered source changes, and
    it changes before any byte measurement.
    """
    result = dict(envelope)
    created = result.get("created_at")
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        result["created_at"] = utc_iso(created)
    author = result.get("author")
    if isinstance(author, dict):
        result["author"] = {k: v for k, v in author.items() if k != "employee_id"}
    for field in ("recipients", "participants"):
        people = result.get(field)
        if isinstance(people, list):
            result[field] = [
                {k: v for k, v in item.items() if k != "employee_id"}
                if isinstance(item, dict)
                else item
                for item in people
            ]
    return result


def _encoded_size(value: Any) -> int:
    return len(encoded(value).encode("utf-8"))


def _bounded_envelope(envelope: dict[str, Any], limit: int) -> tuple[dict[str, Any], bool]:
    """Fit one envelope, preserving its identity and explicitly marking loss."""
    if _encoded_size(envelope) <= limit:
        return envelope, False
    if limit <= 0:
        return {"message_id": envelope["message_id"], "omitted": "source envelope"}, True

    # The body is the only unstructured, potentially large field.  Binary
    # search avoids cutting UTF-8 and leaves all attribution metadata intact.
    candidate = dict(envelope)
    body = str(candidate.pop("body", ""))
    candidate["body"] = ""
    candidate["body_omitted"] = True
    if _encoded_size(candidate) > limit:
        minimal = {"message_id": envelope["message_id"], "omitted": "source envelope"}
        return minimal, True
    low, high, best = 0, len(body), ""
    while low <= high:
        middle = (low + high) // 2
        candidate["body"] = body[:middle]
        if _encoded_size(candidate) <= limit:
            best = candidate["body"]
            low = middle + 1
        else:
            high = middle - 1
    candidate["body"] = best
    return candidate, True


def select_context(
    rows: list[dict[str, Any]],
    conversation_id: str,
    *,
    envelope,
    matching_count: int | None = None,
) -> ContextSnapshot:
    """Take rows in the caller's priority order while they fit; return them chronologically.

    The caller orders rows newest first within the conversation asked about, then the
    conversations it continues, so the budget serves the conversation itself before its
    history. The first row is the one an excerpt may be made of.
    """
    matching = list(rows)
    selected: list[dict[str, Any]] = []
    omissions: list[dict[str, str]] = []
    used = 0
    for index, row in enumerate(matching):
        if index >= MAX_CONTEXT_MESSAGES:
            omissions.append({"message_id": row["message_id"], "reason": "message_count_limit"})
            continue
        item = _model_facing(envelope(row))
        # JSON-lines rendering has one newline between envelopes.  Reserve it
        # during selection so the prompt's measured source bytes stay bounded.
        remaining = MAX_CONTEXT_BYTES - used - (1 if selected else 0)
        if remaining <= 0:
            omissions.append({"message_id": row["message_id"], "reason": "source_byte_limit"})
            omissions.extend(
                {"message_id": older["message_id"], "reason": "source_byte_limit"}
                for older in matching[index + 1 :]
            )
            break
        if index == 0:
            bounded, truncated = _bounded_envelope(item, remaining)
        else:
            # Preserve complete older envelopes. Once the newest envelope fits,
            # an older envelope that does not fit is an omission, never a silent
            # excerpt that could displace attribution fields.
            bounded, truncated = item, False
        size = _encoded_size(bounded)
        if size > remaining:
            omissions.append({"message_id": row["message_id"], "reason": "source_byte_limit"})
            omissions.extend(
                {"message_id": older["message_id"], "reason": "source_byte_limit"}
                for older in matching[index + 1 :]
            )
            break
        selected.append(bounded)
        used += size + (1 if len(selected) > 1 else 0)
        if truncated:
            omissions.append(
                {"message_id": row["message_id"], "reason": "source_envelope_truncated"}
            )
        # A bounded excerpt of the newest message is the required fallback;
        # older messages cannot displace it.
        if truncated:
            for older in matching[index + 1 :]:
                omissions.append({"message_id": older["message_id"], "reason": "source_byte_limit"})
            break
    order = {row["message_id"]: (row["sequence"], row["message_id"]) for row in matching}
    selected.sort(key=lambda item: order[item["message_id"]])
    selected_ids = tuple(item["message_id"] for item in selected)
    return ContextSnapshot(
        conversation_id=conversation_id,
        messages=tuple(selected),
        source_message_ids=selected_ids,
        omissions=tuple(omissions),
        input_bytes=used,
        matching_count=len(matching) if matching_count is None else matching_count,
    )
