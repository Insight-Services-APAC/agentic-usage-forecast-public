"""Tests for the in-process nightly-sync pure helpers."""
from __future__ import annotations

from datetime import UTC, date, datetime

from aeuf.core.nightly import (
    gap_days,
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


def test_gap_days_returns_every_uningested_day_in_the_window():
    ingested = {date(2026, 6, 3), date(2026, 6, 5)}
    assert gap_days(ingested, last_expected=date(2026, 6, 5), max_back=5) == [
        date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 4),
    ]


def test_gap_days_empty_when_window_fully_ingested():
    ingested = {date(2026, 6, 3), date(2026, 6, 4), date(2026, 6, 5)}
    assert gap_days(ingested, last_expected=date(2026, 6, 5), max_back=3) == []


def test_gap_days_never_synced_returns_whole_window():
    assert gap_days(set(), last_expected=date(2026, 6, 5), max_back=3) == [
        date(2026, 6, 3), date(2026, 6, 4), date(2026, 6, 5),
    ]


def test_gap_days_revisits_a_hole_below_a_later_success():
    """The regression this replaces. The old high-water-mark walk started after the
    newest success, so a hole with a later success above it was unreachable and a
    manual sync of a recent day permanently hid older holes."""
    ingested = {date(2026, 6, 5)}          # newest day fine, everything before missing
    days = gap_days(ingested, last_expected=date(2026, 6, 5), max_back=4)
    assert days == [date(2026, 6, 2), date(2026, 6, 3), date(2026, 6, 4)]


def test_gap_days_is_capped_to_max_back():
    days = gap_days(set(), last_expected=date(2026, 6, 5), max_back=7)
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


# ── last_expected_day ───────────────────────────────────────────────────────
# The coverage view's false-alarm guard: the nightly fires at `hour` UTC and syncs
# yesterday, so a day is only "due" once that hour has passed the following day.
# Without this, the newest cell reads `missing` for 17 hours of every day.
def test_last_expected_day_before_sync_hour_excludes_yesterday():
    from datetime import UTC, date, datetime

    from aeuf.core.nightly import last_expected_day

    # 09:00 UTC, nightly at 17:00: yesterday has NOT been synced yet.
    now = datetime(2026, 7, 31, 9, 0, tzinfo=UTC)
    assert last_expected_day(now, 17) == date(2026, 7, 29)


def test_last_expected_day_after_sync_hour_includes_yesterday():
    from datetime import UTC, date, datetime

    from aeuf.core.nightly import last_expected_day

    now = datetime(2026, 7, 31, 17, 30, tzinfo=UTC)
    assert last_expected_day(now, 17) == date(2026, 7, 30)


def test_last_expected_day_boundary_and_wrapping_hour():
    from datetime import UTC, date, datetime

    from aeuf.core.nightly import last_expected_day

    # Exactly at the sync hour counts as due.
    assert last_expected_day(datetime(2026, 7, 31, 17, 0, tzinfo=UTC), 17) == date(2026, 7, 30)
    # Hour is taken modulo 24, matching nightly_hour_utc's own normalisation.
    assert last_expected_day(datetime(2026, 7, 31, 2, 0, tzinfo=UTC), 25) == date(2026, 7, 30)
    # Month boundary.
    assert last_expected_day(datetime(2026, 8, 1, 3, 0, tzinfo=UTC), 17) == date(2026, 7, 30)
