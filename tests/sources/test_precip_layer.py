"""The recent-rain layer against the test Postgres (issue #226)."""

from __future__ import annotations

import datetime as dt

import psycopg
import pytest

from foray import cache
from foray.config import Settings
from foray.scoring import build_phenology, rank_destinations
from foray.sources import ingest, precip

CELL = 4
GENUS = 55555
# One grid cell around (45.1, -122.1).
LAT, LNG = 45.1, -122.1


def _seed_obs(con: psycopg.Connection, rows: list[tuple]) -> None:
    with con.cursor() as cur:
        cur.execute(
            "INSERT INTO taxa (taxon_id, name, common_name, rank) VALUES (%s, %s, %s, 'genus')",
            (GENUS, "Boletus", "Boletes"),
        )
        cur.executemany(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month, quality_grade, obscured)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'research', %s)",
            rows,
        )


def test_refresh_precipitation_populates_the_layer_and_flows_to_ranking(
    con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_obs(con, [(i, GENUS, LAT, LNG, dt.date(2026, 5, 15), 5, False) for i in range(1, 6)])
    build_phenology(con, CELL)

    def fake_recent_batch(
        centers: list[tuple[float, float]], *, past_days: int = 30, client: object = None
    ) -> list[dict[dt.date, float | None]]:
        today = dt.date.today()
        series: dict[dt.date, float | None] = {today - dt.timedelta(days=i): 3.0 for i in range(past_days + 1)}
        return [series for _ in centers]

    monkeypatch.setattr(precip, "fetch_recent_precip_batch", fake_recent_batch)
    written = ingest.refresh_precipitation(con, Settings())
    assert written >= 1

    ranked = rank_destinations(
        con, months=[5], taxon_ids=[GENUS], home_lat=LAT, home_lng=LNG, radius_km=200, h3_resolution=CELL
    )
    assert ranked
    assert ranked[0].precip_recent_7d_mm == 21.0  # 7 * 3.0
    assert ranked[0].precip_recent_14d_mm == 42.0


def test_refresh_precipitation_skips_fresh_regions_and_batches(
    con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_obs(con, [(i, GENUS, LAT, LNG, dt.date(2026, 5, 15), 5, False) for i in range(1, 4)])
    build_phenology(con, CELL)
    region_row = con.execute("SELECT region_id FROM regions LIMIT 1").fetchone()
    assert region_row is not None
    region_id = region_row[0]
    con.execute(
        "INSERT INTO precipitation (region_id, precip_7d_mm, updated_at) VALUES (%s, 5.0, now())",
        [region_id],
    )

    def fake_recent_batch(
        centers: list[tuple[float, float]], *, past_days: int = 30, client: object = None
    ) -> list[dict[dt.date, float | None]]:
        raise AssertionError("should not fetch a region refreshed moments ago")

    monkeypatch.setattr(precip, "fetch_recent_precip_batch", fake_recent_batch)
    assert ingest.refresh_precipitation(con, Settings()) == 0


def test_stale_precip_region_ids_treats_null_updated_at_as_stale(con: psycopg.Connection) -> None:
    _seed_obs(con, [(i, GENUS, LAT, LNG, dt.date(2026, 5, 15), 5, False) for i in range(1, 4)])
    build_phenology(con, CELL)
    region_row = con.execute("SELECT region_id FROM regions LIMIT 1").fetchone()
    assert region_row is not None
    con.execute("INSERT INTO precipitation (region_id, updated_at) VALUES (%s, NULL)", [region_row[0]])
    assert region_row[0] in cache.stale_precip_region_ids(con, 20)
