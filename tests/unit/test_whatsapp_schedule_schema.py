"""
Unit tests for app/schemas/whatsapp_schedule.py

Covers TimeWindow and WhatsAppActiveHours validation:
  - Valid normal window (same-day)
  - Valid cross-midnight window (next_day=True)
  - end <= start without next_day → 422
  - end >= start with next_day → 422
  - Overlap between two windows on same day → 422
  - Invalid time format → 422
  - to_jsonb / from_jsonb round-trip
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.whatsapp_schedule import TimeWindow, WhatsAppActiveHours

# ── TimeWindow ────────────────────────────────────────────────────────────────


def test_timewindow_valid_normal():
    w = TimeWindow(start="09:00", end="17:00", next_day=False)
    assert w.start == "09:00"
    assert w.end == "17:00"
    assert w.next_day is False


def test_timewindow_valid_crossnight():
    w = TimeWindow(start="18:00", end="12:00", next_day=True)
    assert w.next_day is True


def test_timewindow_end_equal_start_raises():
    with pytest.raises(ValidationError) as exc:
        TimeWindow(start="09:00", end="09:00", next_day=False)
    assert "end" in str(exc.value).lower() or "after" in str(exc.value).lower()


def test_timewindow_end_before_start_no_nextday_raises():
    with pytest.raises(ValidationError):
        TimeWindow(start="17:00", end="09:00", next_day=False)


def test_timewindow_end_after_start_with_nextday_raises():
    """next_day=True but end > start is logically wrong."""
    with pytest.raises(ValidationError):
        TimeWindow(start="09:00", end="18:00", next_day=True)


def test_timewindow_end_equal_start_nextday_raises():
    with pytest.raises(ValidationError):
        TimeWindow(start="09:00", end="09:00", next_day=True)


def test_timewindow_invalid_format_hour():
    with pytest.raises(ValidationError):
        TimeWindow(start="25:00", end="10:00")


def test_timewindow_invalid_format_minute():
    with pytest.raises(ValidationError):
        TimeWindow(start="09:60", end="10:00")


def test_timewindow_invalid_format_string():
    with pytest.raises(ValidationError):
        TimeWindow(start="9am", end="10:00")


# ── WhatsAppActiveHours ───────────────────────────────────────────────────────


def test_empty_schedule_is_valid():
    """All days empty → valid (no restriction)."""
    h = WhatsAppActiveHours()
    assert h.monday == []
    assert h.sunday == []


def test_single_window_per_day_valid():
    h = WhatsAppActiveHours(
        monday=[TimeWindow(start="09:00", end="17:00")],
        friday=[TimeWindow(start="18:00", end="12:00", next_day=True)],
    )
    assert len(h.monday) == 1
    assert len(h.friday) == 1


def test_two_non_overlapping_windows_valid():
    h = WhatsAppActiveHours(
        monday=[
            TimeWindow(start="08:00", end="12:00"),
            TimeWindow(start="14:00", end="18:00"),
        ]
    )
    assert len(h.monday) == 2


def test_overlapping_windows_raises():
    with pytest.raises(ValidationError) as exc:
        WhatsAppActiveHours(
            monday=[
                TimeWindow(start="08:00", end="12:00"),
                TimeWindow(start="11:00", end="15:00"),  # overlaps 11-12
            ]
        )
    assert "overlap" in str(exc.value).lower()


def test_adjacent_windows_no_overlap():
    """Windows that touch at end==start of next are NOT overlapping."""
    h = WhatsAppActiveHours(
        monday=[
            TimeWindow(start="08:00", end="12:00"),
            TimeWindow(start="12:00", end="17:00"),
        ]
    )
    assert len(h.monday) == 2


def test_crossnight_overlap_with_same_day_raises():
    """Cross-midnight window + overlapping same-day window → error."""
    with pytest.raises(ValidationError):
        WhatsAppActiveHours(
            monday=[
                TimeWindow(start="20:00", end="08:00", next_day=True),
                TimeWindow(start="21:00", end="23:00"),  # overlaps the cross-midnight part
            ]
        )


def test_invalid_day_ignored():
    """Extra unknown fields are silently ignored by Pydantic."""
    h = WhatsAppActiveHours.model_validate(
        {
            "monday": [{"start": "09:00", "end": "17:00", "next_day": False}],
            "holiday": [{"start": "10:00", "end": "14:00"}],  # unknown day, ignored
        }
    )
    assert len(h.monday) == 1


# ── Serialisation round-trip ──────────────────────────────────────────────────


def test_to_jsonb_includes_all_days():
    h = WhatsAppActiveHours(
        monday=[TimeWindow(start="09:00", end="17:00")],
    )
    data = h.to_jsonb()
    assert set(data.keys()) == {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
    assert data["monday"] == [{"start": "09:00", "end": "17:00", "next_day": False}]
    assert data["tuesday"] == []


def test_from_jsonb_round_trip():
    original = {
        "monday": [{"start": "09:00", "end": "17:00", "next_day": False}],
        "tuesday": [],
        "wednesday": [],
        "thursday": [],
        "friday": [{"start": "18:00", "end": "12:00", "next_day": True}],
        "saturday": [],
        "sunday": [],
    }
    h = WhatsAppActiveHours.from_jsonb(original)
    assert h.monday[0].start == "09:00"
    assert h.friday[0].next_day is True
    assert h.to_jsonb() == original


def test_from_jsonb_invalid_raises():
    with pytest.raises(ValidationError):
        WhatsAppActiveHours.from_jsonb(
            {"monday": [{"start": "09:00", "end": "08:00", "next_day": False}]}
        )
