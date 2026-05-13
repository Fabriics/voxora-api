"""
Pydantic v2 schema for WhatsApp Sofia active_hours JSONB field.

Structure:
  {
    "monday":    [{"start": "09:00", "end": "17:00", "next_day": false}],
    "tuesday":   [],
    ...,
    "sunday":    [{"start": "18:00", "end": "12:00", "next_day": true}]
  }

Rules enforced:
  - start / end must match HH:MM (00:00–23:59)
  - next_day=False → end > start (window stays within the same day)
  - next_day=True  → end < start (window crosses midnight; end is on the next day)
  - No two windows on the same day may overlap
    Cross-midnight windows are expanded by +24 h to detect overlaps correctly.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, field_validator, model_validator

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_ALL_DAYS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
)


def _parse_minutes(value: str) -> int:
    """'HH:MM' → total minutes from midnight."""
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def _windows_overlap(a: "TimeWindow", b: "TimeWindow") -> bool:
    """
    Return True if two windows (on the same day) overlap.

    Cross-midnight windows (next_day=True) are expanded: their end is treated
    as (end + 1440) minutes so comparisons stay in a single integer space.
    """
    s_a = _parse_minutes(a.start)
    e_a = _parse_minutes(a.end) + (1440 if a.next_day else 0)
    s_b = _parse_minutes(b.start)
    e_b = _parse_minutes(b.end) + (1440 if b.next_day else 0)
    # Two half-open intervals [s, e) overlap iff s_a < e_b and s_b < e_a
    return s_a < e_b and s_b < e_a


class TimeWindow(BaseModel):
    """A single active time window within a day."""

    start: str
    end: str
    next_day: bool = False

    @field_validator("start", "end")
    @classmethod
    def validate_hhmm(cls, v: str) -> str:
        if not _HHMM_RE.match(v):
            raise ValueError(f"Time must be HH:MM (00:00–23:59), got '{v}'")
        return v

    @model_validator(mode="after")
    def validate_direction(self) -> "TimeWindow":
        s = _parse_minutes(self.start)
        e = _parse_minutes(self.end)
        if not self.next_day:
            if e <= s:
                raise ValueError(
                    f"end '{self.end}' must be after start '{self.start}' "
                    "when next_day is False"
                )
        else:
            if e >= s:
                raise ValueError(
                    f"For a cross-midnight window (next_day=True), end '{self.end}' "
                    f"must be before start '{self.start}'"
                )
        return self


def _validate_no_overlap(windows: list[TimeWindow]) -> list[TimeWindow]:
    for i in range(len(windows)):
        for j in range(i + 1, len(windows)):
            if _windows_overlap(windows[i], windows[j]):
                raise ValueError(
                    f"Windows overlap: {windows[i].start}–{windows[i].end} "
                    f"and {windows[j].start}–{windows[j].end}"
                )
    return windows


class WhatsAppActiveHours(BaseModel):
    """Per-day schedule of active windows for Sofia on WhatsApp."""

    monday: list[TimeWindow] = []
    tuesday: list[TimeWindow] = []
    wednesday: list[TimeWindow] = []
    thursday: list[TimeWindow] = []
    friday: list[TimeWindow] = []
    saturday: list[TimeWindow] = []
    sunday: list[TimeWindow] = []

    @field_validator(*_ALL_DAYS, mode="after")
    @classmethod
    def validate_no_overlap(cls, windows: list[TimeWindow]) -> list[TimeWindow]:
        return _validate_no_overlap(windows)

    def to_jsonb(self) -> dict[str, Any]:
        """Serialize to the JSONB dict stored in the database."""
        return {
            day: [w.model_dump() for w in getattr(self, day)]
            for day in _ALL_DAYS
        }

    @classmethod
    def from_jsonb(cls, data: dict[str, Any]) -> "WhatsAppActiveHours":
        """Deserialize from DB JSONB dict (validates on construction)."""
        return cls.model_validate(data)
