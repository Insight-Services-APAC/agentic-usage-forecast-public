"""Tests for the Copilot billing-API ingestion (stubbed transport — no network)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from aeuf.core.github_billing import (
    _items_to_raw_df,
    _merge_seats,
    _seats_from_events,
    fetch_ai_credit_usage,
    fetch_copilot_seats,
    ingest_copilot_billing_day,
)
from aeuf.core.store import connect, ensure_events_schema


def _item(sku: str, model: str, gross: float) -> dict:
    return {
        "product": "Copilot", "sku": sku, "model": model, "unitType": "ai-credits",
        "pricePerUnit": 0.01, "grossQuantity": gross, "grossAmount": gross * 0.01,
        "discountQuantity": gross, "discountAmount": gross * 0.01,
        "netQuantity": 0.0, "netAmount": 0.0,
    }


def _stub(seats=None, usage_by_user=None, *, calls=None):
    """Transport stub: routes by URL to seats / per-user usage payloads."""
    def tx(url: str, token: str) -> dict:
        if calls is not None:
            calls.append(url)
        if "/copilot/billing/seats" in url:
            return {"seats": seats or []}
        if "/ai_credit/usage" in url:
            user = (parse_qs(urlparse(url).query).get("user") or [None])[0]
            return {"usageItems": (usage_by_user or {}).get(user, [])}
        return {}
    return tx


def test_fetch_ai_credit_usage_builds_url_and_returns_items():
    calls: list[str] = []
    tx = _stub(usage_by_user={"alice": [_item("Copilot AI Credits", "GPT-4.1", 10.0)]}, calls=calls)
    items = fetch_ai_credit_usage(
        "tok", enterprise="ent", year=2026, month=6, day=5, user="alice", transport=tx,
    )
    assert len(items) == 1
    url = calls[0]
    assert "/enterprises/ent/settings/billing/ai_credit/usage" in url
    q = parse_qs(urlparse(url).query)
    assert q["year"] == ["2026"] and q["month"] == ["6"] and q["day"] == ["5"]
    assert q["user"] == ["alice"]
    assert "organization" not in q  # per-user fetch must NOT also send organization


def test_fetch_ai_credit_usage_rejects_org_and_user_combo():
    """GitHub returns HTTP 400 for organization+user together — fail fast before the call."""
    with pytest.raises(ValueError, match="both organization and user"):
        fetch_ai_credit_usage("tok", enterprise="ent", year=2026, month=6, organization="o", user="u")


def test_ingest_fetches_per_user_without_organization():
    """Regression: ingest must fetch by user= alone (not organization+user, which 400s)."""
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as d:
        conn = connect(_P(d) / "e.duckdb")
        ensure_events_schema(conn)
        seats = [{"assignee": {"login": "alice"}, "organization": {"login": "apac"}}]
        calls: list[str] = []
        tx = _stub(seats, {"alice": [_item("Copilot AI Credits", "GPT-4.1", 10.0)]}, calls=calls)
        ingest_copilot_billing_day(conn, "tok", enterprise="ent", day=date(2026, 6, 5), transport=tx)
        usage_calls = [u for u in calls if "/ai_credit/usage" in u]
        assert usage_calls, "no per-user usage calls were made"
        assert all("organization=" not in u for u in usage_calls)
        assert all("user=alice" in u for u in usage_calls)
        conn.close()


def test_fetch_copilot_seats_paginates_and_extracts_login_org():
    page1 = [{"assignee": {"login": f"u{i}"}, "organization": {"login": "apac"}} for i in range(100)]
    page2 = [{"assignee": {"login": "tail"}, "organization": {"login": "emea"}}]
    def tx(url, token):
        page = int((parse_qs(urlparse(url).query).get("page") or ["1"])[0])
        return {"seats": page1 if page == 1 else (page2 if page == 2 else [])}
    seats = fetch_copilot_seats("tok", enterprise="ent", transport=tx)
    assert len(seats) == 101
    assert ("tail", "emea") in seats and ("u0", "apac") in seats


def test_fetch_copilot_seats_returns_empty_on_error():
    def tx(url, token):
        raise RuntimeError("403")
    assert fetch_copilot_seats("tok", enterprise="ent", transport=tx) == []


def test_sku_normalisation_and_agent_kind_via_transform():
    from aeuf.adapters import copilot
    raw = _items_to_raw_df(
        [_item("Copilot AI Credits", "Claude Sonnet 4.6", 100.0),
         _item("Copilot Cloud Agent", "Coding Agent model", 50.0)],
        day="2026-06-05", login="alice", org="apac",
    )
    out = copilot.transform(raw, source="test")
    kinds = out.set_index("model")["agent_kind"].to_dict()
    assert kinds["Claude Sonnet 4.6"] == "interactive"      # copilot_ai_credit
    assert kinds["Coding Agent model"] == "coding-agent"     # Cloud Agent -> coding_agent_ai_credit
    assert set(out["unit_type"].dropna()) == {"ai-credits"}
    # quantity_requests = grossQuantity; native_cost = grossAmount (billable)
    sonnet = out[out["model"] == "Claude Sonnet 4.6"].iloc[0]
    assert round(float(sonnet["quantity_requests"]), 2) == 100.0
    assert round(float(sonnet["native_cost_usd"]), 4) == 1.0


def test_merge_seats_prefers_org_bearing_entry():
    merged = dict(_merge_seats([("alice", "apac")], [("alice", None), ("bob", "emea")]))
    assert merged["alice"] == "apac"
    assert merged["bob"] == "emea"


def test_ingest_day_end_to_end_and_idempotent(tmp_path: Path):
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    seats = [
        {"assignee": {"login": "alice"}, "organization": {"login": "acme-apac"}},
        {"assignee": {"login": "bob"}, "organization": {"login": "acme-emea"}},
    ]
    usage = {
        "alice": [_item("Copilot AI Credits", "Claude Sonnet 4.6", 100.0)],
        "bob": [_item("Copilot Cloud Agent", "Coding Agent model", 50.0)],
    }
    tx = _stub(seats, usage)
    res = ingest_copilot_billing_day(conn, "tok", enterprise="ent", day=date(2026, 6, 5), transport=tx)
    assert res["status"] == "success" and res["users"] == 2 and res["new_rows"] == 2

    rows = dict(conn.execute(
        "SELECT actor_id, quantity_requests FROM events WHERE vendor='copilot'"
    ).fetchall())
    assert rows["copilot:acme-apac:alice"] == 100.0
    assert rows["copilot:acme-emea:bob"] == 50.0

    # Re-running the same day upserts (no duplicates).
    res2 = ingest_copilot_billing_day(conn, "tok", enterprise="ent", day=date(2026, 6, 5), transport=tx)
    assert res2["new_rows"] == 0
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
    conn.close()


def test_ingest_all_users_fail_reports_error_not_success(tmp_path: Path):
    """A total per-user failure (e.g. bad token) must NOT report success."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    seats = [{"assignee": {"login": "alice"}, "organization": {"login": "apac"}}]

    def tx(url, token):
        if "/copilot/billing/seats" in url:
            return {"seats": seats}
        raise RuntimeError("401 bad credentials")  # every ai_credit call fails

    res = ingest_copilot_billing_day(conn, "tok", enterprise="ent", day=date(2026, 6, 5), transport=tx)
    assert res["status"] == "error"
    assert res["new_rows"] == 0 and res["users_failed"] >= 1
    conn.close()


def test_ingest_partial_when_some_users_fail(tmp_path: Path):
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    seats = [
        {"assignee": {"login": "alice"}, "organization": {"login": "apac"}},
        {"assignee": {"login": "bob"}, "organization": {"login": "emea"}},
    ]

    def tx(url, token):
        if "/copilot/billing/seats" in url:
            return {"seats": seats}
        if "user=alice" in url:
            return {"usageItems": [_item("Copilot AI Credits", "GPT-4.1", 10.0)]}
        raise RuntimeError("bob failed")

    res = ingest_copilot_billing_day(conn, "tok", enterprise="ent", day=date(2026, 6, 5), transport=tx)
    assert res["status"] == "partial"
    assert res["users"] == 1 and res["users_failed"] == 1 and res["new_rows"] == 1
    conn.close()


def test_ingest_day_falls_back_to_events_when_no_api_seats(tmp_path: Path):
    """No API seats → enumerate users already in events."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    # Seed one prior copilot row so the fallback has a (login, org).
    seats = [{"assignee": {"login": "alice"}, "organization": {"login": "acme-apac"}}]
    ingest_copilot_billing_day(
        conn, "tok", enterprise="ent", day=date(2026, 6, 4),
        transport=_stub(seats, {"alice": [_item("Copilot AI Credits", "GPT-4.1", 10.0)]}),
    )
    # Now API returns NO seats; fallback should still find alice from events.
    fb = _seats_from_events(conn)
    assert ("alice", "acme-apac") in fb
    res = ingest_copilot_billing_day(
        conn, "tok", enterprise="ent", day=date(2026, 6, 5),
        transport=_stub([], {"alice": [_item("Copilot AI Credits", "GPT-4.1", 20.0)]}),
    )
    assert res["status"] == "success" and res["users"] == 1
    conn.close()
