"""Tests for the in-process nightly-sync pure helpers."""
from __future__ import annotations

from datetime import UTC, date, datetime

from aeuf.core.nightly import (
    catchup_days,
    nightly_enabled,
    nightly_hour_utc,
    seconds_until_hour,
)


def _utc(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=UTC)


def test_seconds_until_hour_later_today():
    assert seconds_until_hour(17, _utc(2026, 6, 6, 10)) == 7 * 3600


def test_seconds_until_hour_rolls_to_tomorrow_when_past():
    assert seconds_until_hour(17, _utc(2026, 6, 6, 18)) == 23 * 3600


def test_seconds_until_hour_exact_match_rolls_a_full_day():
    assert seconds_until_hour(17, _utc(2026, 6, 6, 17)) == 24 * 3600


def test_catchup_never_synced_returns_just_yesterday():
    assert catchup_days(None, date(2026, 6, 6)) == [date(2026, 6, 5)]


def test_catchup_already_current_returns_empty():
    # last synced = yesterday → nothing to do
    assert catchup_days(date(2026, 6, 5), date(2026, 6, 6)) == []


def test_catchup_fills_the_gap():
    assert catchup_days(date(2026, 6, 1), date(2026, 6, 6)) == [
        date(2026, 6, 2), date(2026, 6, 3), date(2026, 6, 4), date(2026, 6, 5),
    ]


def test_catchup_is_capped_to_max_back():
    days = catchup_days(date(2026, 5, 1), date(2026, 6, 6), max_back=7)
    assert len(days) == 7
    assert days[0] == date(2026, 5, 30) and days[-1] == date(2026, 6, 5)


def test_nightly_enabled_and_hour_from_env(monkeypatch):
    monkeypatch.delenv("AEUF_NIGHTLY_SYNC_ENABLED", raising=False)
    assert nightly_enabled() is False
    monkeypatch.setenv("AEUF_NIGHTLY_SYNC_ENABLED", "true")
    assert nightly_enabled() is True
    monkeypatch.setenv("AEUF_NIGHTLY_SYNC_ENABLED", "TRUE")
    assert nightly_enabled() is True

    monkeypatch.delenv("AEUF_NIGHTLY_SYNC_HOUR_UTC", raising=False)
    assert nightly_hour_utc() == 17
    monkeypatch.setenv("AEUF_NIGHTLY_SYNC_HOUR_UTC", "3")
    assert nightly_hour_utc() == 3
    monkeypatch.setenv("AEUF_NIGHTLY_SYNC_HOUR_UTC", "bogus")
    assert nightly_hour_utc() == 17  # falls back on a bad value
