"""Pure helpers for the in-process nightly Copilot billing sync.

The app schedules itself (it is always-on with minReplicas=1, the sole DuckDB writer,
and holds the token from Key Vault), so there is no external trigger, no cron secret,
and no Easy-Auth exclusion. These helpers are side-effect-free for testing; the loop
that uses them lives in `design_app/server.py`.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta


def nightly_enabled() -> bool:
    """The scheduler runs only when explicitly switched on."""
    return os.environ.get("AEUF_NIGHTLY_SYNC_ENABLED", "").strip().lower() == "true"


def nightly_hour_utc() -> int:
    """UTC hour-of-day to run (default 17:00 UTC ~= 03:00 AEST, off-hours)."""
    try:
        return int(os.environ.get("AEUF_NIGHTLY_SYNC_HOUR_UTC", "17")) % 24
    except ValueError:
        return 17


def seconds_until_hour(hour: int, now: datetime) -> float:
    """Seconds from `now` until the next occurrence of HH:00 (same tz as `now`)."""
    target = now.replace(hour=hour % 24, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def last_expected_day(now: datetime, hour: int) -> date:
    """Newest day the nightly should already have ingested.

    The loop fires at `hour` UTC and syncs *yesterday*, so a given day D is only due
    once `hour` has passed on D+1. Before that, D has legitimately not been synced and
    reporting it as a gap is a false alarm: a coverage view that flags it every morning
    trains the operator to ignore the view, which is how a real gap survives.
    """
    today = now.date()
    return today - timedelta(days=1 if now.hour >= hour % 24 else 2)


def gap_days(
    ingested: set[date], *, last_expected: date, max_back: int = 7,
) -> list[date]:
    """Every day in the trailing window that is NOT already ingested, oldest first.

    Replaces the previous high-water-mark walk, which started at `last_success + 1`
    and so could never revisit a day BELOW the newest success. One failed night left
    a permanent hole, and a manual sync of a recent day pushed the mark past older
    holes, hiding them for good. This is a set difference instead: a day is a gap if
    it is not ingested, regardless of what happened after it.

    `ingested` should contain only days that genuinely landed. A `partial` day (some
    users errored) and a zero-row `success` both look done and are not.
    """
    start = last_expected - timedelta(days=max_back - 1)
    span = (last_expected - start).days + 1
    return [
        d for d in (start + timedelta(days=i) for i in range(span))
        if d not in ingested
    ]
