"""ccusage `--json daily` per-user export → canonical events.

Source shape documented in the vault:
  docs/31-Technical-Patterns/llm/ccusage-claude-code-usage-analysis.md

ccusage is a local-file reader (no Anthropic per-user usage API exists for Max/Pro
subscribers). Each user runs `ccusage daily --json` on their own machine; we ingest
the resulting JSON here. There is no username field in the export — actor identity
must be supplied to the adapter.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pandas as pd

from aeuf.core.schema import column_names, pandas_dtypes, validate_dataframe

if TYPE_CHECKING:
    import duckdb

VENDOR: Final[str] = "claude-code"
PRODUCT: Final[str] = "claude-code"
# v1: every row is 'interactive'. ccusage does not expose a headless-vs-interactive
# signal in the daily aggregate, so refining this requires walking JSONL session
# metadata directly — out of scope until the dataset demands it.
DEFAULT_AGENT_KIND: Final[str] = "interactive"


class CcusageSchemaError(ValueError):
    """The supplied JSON does not look like a `ccusage --json daily` export."""


def _empty_canonical_df() -> pd.DataFrame:
    cols = {name: pd.Series([], dtype=dt) for name, dt in pandas_dtypes().items()}
    return pd.DataFrame(cols)[list(column_names())]


def _row_hash(parts: list[str]) -> str:
    """blake2s-128 hex digest over the unit-separator-joined parts."""
    joined = "\x1f".join(parts)
    return hashlib.blake2s(joined.encode("utf-8"), digest_size=16).hexdigest()


def _coerce_int(value: Any, *, where: str) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError) as e:
        raise CcusageSchemaError(f"non-integer token count at {where}: {value!r}") from e


def _coerce_float(value: Any, *, where: str) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError) as e:
        raise CcusageSchemaError(f"non-numeric cost at {where}: {value!r}") from e


def transform(
    payload: dict,
    *,
    actor: str,
    org: str | None = None,
    cost_center: str | None = None,
    source: str,
) -> pd.DataFrame:
    """Project a ccusage daily JSON payload onto the canonical schema.

    One canonical event per (date, modelBreakdown). If the export was generated with
    ``ccusage --group-by-project``, the ``project`` field is folded into the row hash
    so per-project rows do not collide on ``(date, model)``, but the project value
    itself is not surfaced as a canonical column.
    """
    if not isinstance(payload, dict):
        raise CcusageSchemaError(f"expected dict at top level, got {type(payload).__name__}")
    daily = payload.get("daily")
    if not isinstance(daily, list):
        raise CcusageSchemaError(
            "expected top-level 'daily' array (was the export generated with "
            "`ccusage daily --json`?)"
        )

    org_for_id = org or "_"
    actor_id = f"{VENDOR}:{org_for_id}:{actor}"
    rows = []
    for i, d in enumerate(daily):
        if not isinstance(d, dict):
            raise CcusageSchemaError(f"daily[{i}] is not a dict: {d!r}")
        date_str = d.get("date")
        if not isinstance(date_str, str):
            raise CcusageSchemaError(f"daily[{i}] missing string 'date'")
        project = d.get("project") or ""
        breakdowns = d.get("modelBreakdowns")
        if breakdowns is None:
            # A daily entry with no model breakdowns yields no canonical rows.
            continue
        if not isinstance(breakdowns, list):
            raise CcusageSchemaError(f"daily[{i}].modelBreakdowns is not a list")
        for j, mb in enumerate(breakdowns):
            if not isinstance(mb, dict):
                raise CcusageSchemaError(f"daily[{i}].modelBreakdowns[{j}] is not a dict")
            model = mb.get("modelName")
            if not isinstance(model, str) or not model:
                raise CcusageSchemaError(
                    f"daily[{i}].modelBreakdowns[{j}] missing 'modelName'"
                )
            where = f"daily[{i}].modelBreakdowns[{j}]"
            inp = _coerce_int(mb.get("inputTokens"), where=f"{where}.inputTokens")
            out = _coerce_int(mb.get("outputTokens"), where=f"{where}.outputTokens")
            cc = _coerce_int(mb.get("cacheCreationTokens"), where=f"{where}.cacheCreationTokens")
            cr = _coerce_int(mb.get("cacheReadTokens"), where=f"{where}.cacheReadTokens")
            cost = _coerce_float(mb.get("cost"), where=f"{where}.cost")
            h = _row_hash([
                VENDOR, actor_id, date_str, project, model,
                str(inp), str(out), str(cc), str(cr), f"{cost:.10f}",
            ])
            rows.append({
                "event_date": date_str,
                "actor_id": actor_id,
                "org": org,
                "cost_center": cost_center,
                "repository": None,  # no repository concept in ccusage
                "vendor": VENDOR,
                "product": PRODUCT,
                "agent_kind": DEFAULT_AGENT_KIND,
                "model": model,
                "sku": None,
                "quantity_requests": None,
                "unit_type": None,  # token-native; quantity_requests is null
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_tokens": cr,
                "cache_creation_tokens": cc,
                "native_cost_usd": cost,
                "normalised_cost_usd": None,
                "quota_tier": None,
                "exceeds_quota": None,
                "source": source,
                "source_row_hash": h,
            })

    if not rows:
        out = _empty_canonical_df()
        validate_dataframe(out)
        return out

    out = pd.DataFrame(rows)
    out["event_date"] = pd.to_datetime(out["event_date"])
    for col in ("actor_id", "org", "cost_center", "repository", "vendor", "product",
                "agent_kind", "model", "sku", "unit_type", "source", "source_row_hash"):
        out[col] = out[col].astype("string")
    for col in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
        out[col] = out[col].astype("Int64")
    out["quantity_requests"] = out["quantity_requests"].astype("Float64")
    out["native_cost_usd"] = out["native_cost_usd"].astype("Float64")
    out["normalised_cost_usd"] = out["normalised_cost_usd"].astype("Float64")
    out["quota_tier"] = out["quota_tier"].astype("Int32")
    out["exceeds_quota"] = out["exceeds_quota"].astype("boolean")
    out = out[list(column_names())]
    validate_dataframe(out)
    return out


def consolidate_ccusage(
    payloads: list[dict], *, email: str, source: str, merge: str = "max"
) -> pd.DataFrame:
    """Merge one-or-more plain ``ccusage daily --json`` payloads into ONE canonical frame
    attributed to ``email`` (actor ``claude-code:_:<email>``).

    ``merge`` controls how multiple files combine, per (date, model):

    - ``"max"`` (SAME machine — re-exports/snapshots of one computer): keep the **most-complete**
      copy of each day (the variant with the most tokens); never sum. ccusage daily for a
      completed day is fixed, but ccusage **prunes old session logs over time**, so a later
      export can report *fewer* tokens for an old day than an earlier one (and an early export's
      capture-day is partial). Taking the max recovers the fullest observation of each day and
      cannot double-count overlaps. Right for "I have an old and a new export of the same machine".
    - ``"sum"`` (DIFFERENT machines — laptop + desktop): **add** across files per (date, model)
      so independent machines are additive. Byte-identical rows are de-duplicated first, so an
      accidental same-file-twice still doesn't double.

    Rejects ``--group-by-project`` exports (a non-empty ``project`` field). Re-uses ``transform``
    for the canonical mapping + hashing.
    """
    if merge not in ("max", "sum"):
        raise ValueError(f"merge must be 'max' or 'sum', got {merge!r}")
    # (date, model) -> { rowid: (i, o, cc, cr, cost) }. Keying by rowid de-dupes byte-identical
    # rows (same machine's day in two files); distinct variants are then max'd or summed.
    variants: dict[tuple[str, str], dict[tuple, tuple[int, int, int, int, float]]] = {}
    for pi, payload in enumerate(payloads):
        if not isinstance(payload, dict):
            raise CcusageSchemaError(f"file {pi}: expected a JSON object at top level")
        daily = payload.get("daily")
        if not isinstance(daily, list):
            raise CcusageSchemaError(
                f"file {pi}: expected a top-level 'daily' array (use `ccusage daily --json`)"
            )
        for i, d in enumerate(daily):
            if not isinstance(d, dict):
                raise CcusageSchemaError(f"file {pi}.daily[{i}] is not an object")
            if d.get("project"):
                raise CcusageSchemaError(
                    f"file {pi}.daily[{i}] has a 'project' value ({d['project']!r}) — this is a "
                    "`--group-by-project` export, which double-counts. Re-run plain "
                    "`ccusage daily --json` (no --group-by-project) and upload that."
                )
            date_str = d.get("date")
            if not isinstance(date_str, str):
                raise CcusageSchemaError(f"file {pi}.daily[{i}] missing string 'date'")
            for j, mb in enumerate(d.get("modelBreakdowns") or []):
                if not isinstance(mb, dict):
                    raise CcusageSchemaError(f"file {pi}.daily[{i}].modelBreakdowns[{j}] is not an object")
                model = mb.get("modelName")
                if not isinstance(model, str) or not model:
                    raise CcusageSchemaError(f"file {pi}.daily[{i}].modelBreakdowns[{j}] missing 'modelName'")
                where = f"file{pi}.daily[{i}].mb[{j}]"
                v_i = _coerce_int(mb.get("inputTokens"), where=f"{where}.inputTokens")
                v_o = _coerce_int(mb.get("outputTokens"), where=f"{where}.outputTokens")
                v_cc = _coerce_int(mb.get("cacheCreationTokens"), where=f"{where}.cacheCreationTokens")
                v_cr = _coerce_int(mb.get("cacheReadTokens"), where=f"{where}.cacheReadTokens")
                v_cost = _coerce_float(mb.get("cost"), where=f"{where}.cost")
                rowid = (v_i, v_o, v_cc, v_cr, f"{v_cost:.10f}")
                variants.setdefault((date_str, model), {})[rowid] = (v_i, v_o, v_cc, v_cr, v_cost)

    by_date: dict[str, list[dict]] = {}
    for (date_str, model), vs in variants.items():
        rows = list(vs.values())
        if merge == "max":  # same machine: most-complete copy of the day (recovers pruned)
            v_i, v_o, v_cc, v_cr, v_cost = max(rows, key=lambda r: r[0] + r[1] + r[2] + r[3])
        else:  # different machines: additive across distinct rows
            v_i = sum(r[0] for r in rows)
            v_o = sum(r[1] for r in rows)
            v_cc = sum(r[2] for r in rows)
            v_cr = sum(r[3] for r in rows)
            v_cost = sum(r[4] for r in rows)
        by_date.setdefault(date_str, []).append({
            "modelName": model, "inputTokens": v_i, "outputTokens": v_o,
            "cacheCreationTokens": v_cc, "cacheReadTokens": v_cr, "cost": v_cost,
        })
    merged = {"daily": [{"date": dt, "modelBreakdowns": mbs} for dt, mbs in sorted(by_date.items())]}
    return transform(merged, actor=email, source=source)


def rehash_canonical_rows(conn: duckdb.DuckDBPyConnection) -> int:
    """Recompute v2 `source_row_hash` in place for existing claude-code events from their
    canonical columns — so a legacy-scheme store adopts v2 WITHOUT re-uploading the
    ccusage data (which is per-user and often unrecoverable).

    Every hash input is retained on the canonical row except `project`, which is '' for
    standard `ccusage --json` ingests (only non-empty under --group-by-project, not used
    for per-user attribution). Deterministic + idempotent: a row already at v2 is skipped,
    and the recomputed hash byte-matches what a fresh ingest of the same row produces.
    Transactional (all-or-nothing). Returns the number of rows updated.
    """
    rows = conn.execute(
        "SELECT source_row_hash, actor_id, event_date, model, input_tokens, output_tokens, "
        "cache_creation_tokens, cache_read_tokens, native_cost_usd "
        "FROM events WHERE vendor = ?",
        [VENDOR],
    ).fetchall()
    updated = 0
    conn.execute("BEGIN TRANSACTION")
    try:
        for old_hash, actor_id, ev_date, model, inp, out, cc, cr, cost in rows:
            new_hash = _row_hash([
                VENDOR, actor_id or "", ev_date.strftime("%Y-%m-%d"), "", model or "",
                str(int(inp or 0)), str(int(out or 0)), str(int(cc or 0)), str(int(cr or 0)),
                f"{float(cost or 0.0):.10f}",
            ])
            if new_hash != old_hash:
                conn.execute(
                    "UPDATE events SET source_row_hash = ? WHERE source_row_hash = ?",
                    [new_hash, old_hash],
                )
                updated += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return updated


def load_json(path: Path | str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def ingest(
    path: Path | str,
    *,
    actor: str,
    org: str | None = None,
    cost_center: str | None = None,
    source: str | None = None,
) -> pd.DataFrame:
    """End-to-end: ccusage JSON path → canonical events DataFrame."""
    p = Path(path)
    if source is None:
        source = f"{VENDOR}:{p.name}:{int(p.stat().st_mtime)}"
    return transform(
        load_json(p),
        actor=actor, org=org, cost_center=cost_center, source=source,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest a ccusage --json (daily) per-user export.",
    )
    parser.add_argument("json_path", type=Path, help="Path to the ccusage JSON.")
    parser.add_argument(
        "--actor", required=True,
        help="Vendor-native user identity. ccusage exports have no username field.",
    )
    parser.add_argument("--org", default=None, help="Organisation tag (optional).")
    parser.add_argument("--cost-center", default=None, help="Cost centre (optional).")
    parser.add_argument("--source", default=None, help="Override source identifier.")
    parser.add_argument(
        "--db", type=Path, default=None,
        help="DuckDB file to load events into. If omitted, only summarises.",
    )
    args = parser.parse_args(argv)
    events = ingest(
        args.json_path,
        actor=args.actor, org=args.org, cost_center=args.cost_center,
        source=args.source,
    )

    print(f"rows: {len(events):,}")
    if len(events):
        print(f"actor_id: {events['actor_id'].iloc[0]}")
        d0, d1 = events["event_date"].min().date(), events["event_date"].max().date()
        print(f"date range: {d0} -> {d1}")
        print(f"models: {sorted(events['model'].unique().tolist())}")
        i = int(events["input_tokens"].sum())
        o = int(events["output_tokens"].sum())
        cr = int(events["cache_read_tokens"].sum())
        cc = int(events["cache_creation_tokens"].sum())
        print(f"tokens in/out/cacheRead/cacheCreate: {i:,} / {o:,} / {cr:,} / {cc:,}")
        print(f"native_cost_usd sum: ${float(events['native_cost_usd'].sum()):,.4f}")
        print(f"hash uniqueness: {events['source_row_hash'].nunique():,} / {len(events):,}")

    if args.db is not None:
        from aeuf.core.store import connect, ensure_events_schema, insert_events
        conn = connect(args.db)
        try:
            ensure_events_schema(conn)
            new_rows, total = insert_events(conn, events)
            print(f"loaded {new_rows:,} new rows into {args.db} (total now {total:,})")
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
