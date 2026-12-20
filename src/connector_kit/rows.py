"""Reading values out of a source's JSON."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

type Row = Mapping[str, Any]
# Where a value comes from: a dotted path such as "properties.name", or a function of the row.
type Getter = str | Callable[[Row], Any]


def pick(row: Row, getter: Getter) -> Any:
    """The value, or None if any part of the path is missing."""
    if callable(getter):
        return getter(row)
    value: Any = row
    for part in getter.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def labelled(*fields: tuple[Getter, str]) -> Callable[[Row], str]:
    """Searchable text with one `Label: value` line for each field that has a value."""

    def text(row: Row) -> str:
        values = ((label, pick(row, getter)) for getter, label in fields)
        return "\n".join(f"{label}: {value}" for label, value in values if value)

    return text


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(UTC) if value else None
