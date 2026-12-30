"""The ``precipitation`` layer table: per-region trailing-window rain totals (issue #226)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection, Sequence

import psycopg

# --- Precipitation cache (issue #226) -------------------------------------------------------


def stale_precip_region_ids(con: psycopg.Connection, older_than_hours: float) -> list[str]:
    """Active region cells whose ``precipitation`` row is missing or older than
    ``older_than_hours`` (issue #226 Part 2). Lets the layer refresh skip cells done recently, so
    a re-run - or one resumed after the scheduler restarted mid-pass - continues instead of
    starting from scratch. Empty when ``regions`` doesn't exist yet."""
    try:
        rows = con.execute(
            """
            SELECT r.region_id
            FROM regions r
            LEFT JOIN precipitation p ON p.region_id = r.region_id
            WHERE p.region_id IS NULL
               OR p.updated_at IS NULL
               OR p.updated_at < now() - make_interval(hours => %s)
            """,
            [older_than_hours],
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        con.rollback()
        return []
    return [region_id for (region_id,) in rows]


def region_precip(con: psycopg.Connection, region_ids: Collection[str]) -> dict[str, dict[str, float | None]]:
    """``region_id -> {"precip_7d_mm", "precip_14d_mm", "precip_30d_mm"}`` from the
    ``precipitation`` layer table (issue #226). Absent when that cell has never been refreshed."""
    if not region_ids:
        return {}
    try:
        rows = con.execute(
            "SELECT region_id, precip_7d_mm, precip_14d_mm, precip_30d_mm FROM precipitation WHERE region_id = ANY(%s)",
            [list(region_ids)],
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        con.rollback()
        return {}
    return {
        region_id: {"precip_7d_mm": mm7, "precip_14d_mm": mm14, "precip_30d_mm": mm30}
        for region_id, mm7, mm14, mm30 in rows
    }


def upsert_region_precip(
    con: psycopg.Connection, rows: Sequence[tuple[str, float | None, float | None, float | None]]
) -> int:
    """Upsert ``(region_id, precip_7d_mm, precip_14d_mm, precip_30d_mm)`` into ``precipitation``."""
    if not rows:
        return 0
    now = dt.datetime.now(dt.UTC)
    with con.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO precipitation (region_id, precip_7d_mm, precip_14d_mm, precip_30d_mm, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (region_id) DO UPDATE SET
                precip_7d_mm = EXCLUDED.precip_7d_mm, precip_14d_mm = EXCLUDED.precip_14d_mm,
                precip_30d_mm = EXCLUDED.precip_30d_mm, updated_at = EXCLUDED.updated_at
            """,
            [(region_id, mm7, mm14, mm30, now) for region_id, mm7, mm14, mm30 in rows],
        )
    return len(rows)
