"""FastAPI route tests over the shared test Postgres (no network beyond it, per python skill)."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import h3
import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from foray import metrics, scoring
from foray import refresh as refresh_module
from foray.api import create_app
from foray.cache import (
    prune_duplicate_campsites_tiled,
    upsert_campsites,
    upsert_public_land,
    upsert_taxa,
    upsert_trails,
)
from foray.config import Home, Settings
from foray.geo import grid_cell, grid_cell_center, h3_edge_length_km
from foray.scoring import TripPlan, build_phenology
from foray.sources import inat
from foray.sources import land as land_source
from foray.sources.trails import _parse_element

CELL = 5
MOREL = 111
CHANT = 222
BOLET = 333
HOME_LAT, HOME_LNG = 47.6, -122.3


@pytest.fixture
def cfg(con: psycopg.Connection) -> Settings:
    upsert_taxa(
        con,
        [
            {"taxon_id": MOREL, "name": "Morchella", "common_name": "Morels", "rank": "genus"},
            {"taxon_id": CHANT, "name": "Cantharellus", "common_name": "Chanterelles", "rank": "genus"},
            {"taxon_id": BOLET, "name": "Boletus", "common_name": "King Boletes", "rank": "genus"},
        ],
    )
    rows = (
        [(obs_id, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, 4, 15), 4, "research", 10) for obs_id in range(1, 11)]
        + [(obs_id, CHANT, HOME_LAT, HOME_LNG, dt.date(2022, 7, 10), 7, "research", 10) for obs_id in range(11, 16)]
        + [(obs_id, BOLET, HOME_LAT, HOME_LNG, dt.date(2022, 9, 5), 9, "research", 10) for obs_id in range(16, 21)]
    )
    with con.cursor() as cur:
        cur.executemany(
            "INSERT INTO observations "
            "(id, taxon_id, lat, lng, observed_on, month, quality_grade, "
            "positional_accuracy) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            rows,
        )
    build_phenology(con, CELL)

    from foray.config import Ingest

    return Settings(
        home=Home(name="Home", lat=HOME_LAT, lng=HOME_LNG, radius_km=200),
        h3_resolution=CELL,
        ingest=Ingest(since_year=2015, quality_grade="research", recent_weeks=8),
        # Pin empty so a FORAY_BASEMAP_URL / FORAY_TERRAIN_URL in the developer's local .env
        # doesn't leak in and flip the CSP / config assertions; the configured-host paths are
        # covered by calling _content_security_policy() directly.
        basemap_url="",
        terrain_url="",
    )


@pytest.fixture
def client(cfg: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(cfg)) as client:
        yield client


@pytest.fixture(autouse=True)
def _no_reverse_geocode_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/api/location` reverse-geocodes server-side (issue #145) when `lat`/`lng` are posted
    without `name` - block the real Nominatim call by default so tests here stay network-free
    per this module's docstring; tests exercising that behavior specifically override this
    locally with their own `monkeypatch.setattr`."""

    def fake_reverse(lat: float, lng: float, *, client: object = None) -> None:
        raise LookupError("network disabled in tests")

    monkeypatch.setattr("foray.api.geocode.reverse", fake_reverse)


@pytest.fixture(autouse=True)
def _no_trail_network_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/api/trails/network` (query param `trail_id`) does a live, node-scoped Overpass query
    (issue: draw the real trail on trailhead selection) when authoritative OSM topology isn't
    already cached - block it by default so tests here stay network-free per this module's
    docstring; this also makes the nearest-cached fallback path deterministic to test rather than
    depending on what the real Overpass API happens to return for a given node id."""

    def fake_network(node_id: int, *, client: object = None) -> None:
        return None

    monkeypatch.setattr("foray.sources.trails.trailhead_network", fake_network)


@pytest.fixture(autouse=True)
def _no_place_geocode_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/api/destinations/{region_id}/place` (issue #206) reverse-geocodes a region's centroid
    on a cache miss - block the real Nominatim call by default, same as `_no_reverse_geocode_network`
    above; tests exercising that behavior specifically override this locally."""

    def fake_notable_place_name(lat: float, lng: float, *, client: object = None) -> None:
        raise httpx.ConnectError("network disabled in tests")

    monkeypatch.setattr("foray.api.geocode.notable_place_name", fake_notable_place_name)


def test_get_config(client: TestClient) -> None:
    response = client.get("/api/config")
    assert response.status_code == 200
    body = response.json()
    assert body["home"]["name"] == "Home"
    assert body["region_radius_km"] == pytest.approx(h3_edge_length_km(CELL))
    assert body["refreshing"] is False
    assert body["basemap_url"] == ""  # both pinned off in the test settings (fixture above)
    assert body["terrain_url"] == ""


def test_security_headers_csp_locks_down_origins(client: TestClient) -> None:
    # No basemap configured in the test settings, so none of the vector-basemap allowances apply.
    csp = client.get("/api/config").headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp
    assert "connect-src 'self' https://nominatim.openstreetmap.org;" in csp
    assert "worker-src 'self';" in csp
    assert "protomaps.github.io" not in csp
    assert "blob:" not in csp


def test_security_headers_csp_opens_up_for_a_configured_basemap_host() -> None:
    from foray.api.security import _content_security_policy

    csp = _content_security_policy("https://cdn.example.com/basemaps/us.pmtiles?v=1")
    connect = csp.split("connect-src", 1)[1].split(";", 1)[0]
    assert "https://cdn.example.com" in connect
    assert "https://protomaps.github.io" in connect
    assert "us.pmtiles" not in csp  # only the origin, not the path
    assert "worker-src 'self' blob:;" in csp
    assert "blob:" in csp.split("img-src", 1)[1].split(";", 1)[0]


def test_security_headers_csp_opens_up_for_a_same_origin_basemap() -> None:
    from foray.api.security import _content_security_policy

    # A relative basemap_url still mounts MapLibre, so it still needs the blob:/asset
    # allowances - only the connect-src origin is skipped ('self' already covers it).
    csp = _content_security_policy("/basemap/us.pmtiles")
    assert "worker-src 'self' blob:;" in csp
    assert "https://protomaps.github.io" in csp.split("connect-src", 1)[1].split(";", 1)[0]
    assert "blob:" in csp.split("img-src", 1)[1].split(";", 1)[0]


def test_security_headers_csp_opens_up_for_a_configured_terrain_host() -> None:
    from foray.api.security import _content_security_policy

    # The DEM tile host joins both connect-src (MapLibre + maplibre-contour fetch the tiles) and
    # img-src (raster-dem tiles decode through the image path); the contour worker needs
    # worker-src blob:.
    csp = _content_security_policy(
        "https://cdn.example.com/basemaps/us.pmtiles",
        "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png",
    )
    connect = csp.split("connect-src", 1)[1].split(";", 1)[0]
    img = csp.split("img-src", 1)[1].split(";", 1)[0]
    assert "https://elevation-tiles-prod.s3.amazonaws.com" in connect
    assert "https://elevation-tiles-prod.s3.amazonaws.com" in img
    assert "/terrarium/" not in csp  # only the origin, not the path
    assert "worker-src 'self' blob:;" in csp


def test_security_headers_csp_terrain_only_still_adds_worker_and_blob() -> None:
    from foray.api.security import _content_security_policy

    # Terrain configured without a vector basemap still mounts MapLibre + the contour worker.
    csp = _content_security_policy("", "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png")
    assert "worker-src 'self' blob:;" in csp
    assert "blob:" in csp.split("img-src", 1)[1].split(";", 1)[0]
    assert "https://elevation-tiles-prod.s3.amazonaws.com" in csp.split("connect-src", 1)[1].split(";", 1)[0]
    # No basemap, so the Protomaps asset host is still absent.
    assert "protomaps.github.io" not in csp


def test_taxa_search_matches_scientific_or_common_name(client: TestClient, con: psycopg.Connection) -> None:
    upsert_taxa(
        con,
        [
            {
                "taxon_id": 47348,
                "name": "Cantharellus",
                "common_name": "Chanterelles",
                "observations_count": 90000,
                "rank": "genus",
            },
            {"taxon_id": 999999, "name": "Obscurella", "common_name": None, "observations_count": 3, "rank": "genus"},
        ],
    )

    response = client.get("/api/taxa/search", params={"q": "chanterelle"})
    assert response.status_code == 200
    # The `client` fixture's own `cfg` fixture also seeds a taxon_id=CHANT "Cantharellus"/
    # "Chanterelles" genus into the shared catalog, so this scientific/common-name search
    # legitimately matches both - check the one this test seeded is among the hits, rather
    # than asserting an exact list (which would be coupled to that unrelated fixture).
    assert {
        "taxon_id": 47348,
        "name": "Cantharellus",
        "common_name": "Chanterelles",
        "rank": "genus",
        "icon": "cantharellus",
        "matched_name": None,
    } in response.json()

    no_common_name = client.get("/api/taxa/search", params={"q": "obscurella"})
    assert no_common_name.json() == [
        {
            "taxon_id": 999999,
            "name": "Obscurella",
            "common_name": None,
            "rank": "genus",
            "icon": "generic",
            "matched_name": None,
        }
    ]


def test_taxa_search_by_rank_and_synonym(client: TestClient, con: psycopg.Connection) -> None:
    """Issue #464: species, family, order and class are searchable, a synonym finds its taxon and is
    reported as the matched name, and ``rank`` narrows the search."""
    upsert_taxa(
        con,
        [
            {"taxon_id": 50814, "name": "Agaricomycetes", "rank": "class"},
            {"taxon_id": 47350, "name": "Cantharellales", "rank": "order", "ancestor_ids": [50814]},
            {"taxon_id": 48423, "name": "Cantharellaceae", "rank": "family", "ancestor_ids": [50814, 47350]},
            {"taxon_id": 55555, "name": "Cantharellus formosus", "rank": "species", "ancestor_ids": [47348]},
        ],
    )
    con.execute(
        "INSERT INTO taxon_names (taxon_id, name, lexicon) VALUES (55555, 'Pacific golden chanterelle', 'English'),"
        " (55555, 'Cantharellus cibarius var. formosus', 'Synonym')"
    )

    by_rank = {
        rank: [hit["name"] for hit in client.get("/api/taxa/search", params={"q": "cantharell", "rank": rank}).json()]
        for rank in ("species", "family", "order", "class")
    }
    assert by_rank == {
        "species": ["Cantharellus formosus"],
        "family": ["Cantharellaceae"],
        "order": ["Cantharellales"],
        "class": [],
    }

    synonym = client.get("/api/taxa/search", params={"q": "golden chanterelle", "rank": "species"}).json()
    assert [(hit["name"], hit["matched_name"]) for hit in synonym] == [
        ("Cantharellus formosus", "Pacific golden chanterelle")
    ]
    assert client.get("/api/taxa/search", params={"q": "x", "rank": "tribe"}).status_code == 422


def test_selected_taxa_empty_for_fresh_device(client: TestClient) -> None:
    client.cookies.set("device_id", "device-genera-fresh0000")
    response = client.get("/api/taxa/selected")
    assert response.status_code == 200
    assert response.json() == []


def test_add_and_remove_selected_taxon_round_trip(client: TestClient, con: psycopg.Connection) -> None:
    upsert_taxa(con, [{"taxon_id": 47348, "name": "Cantharellus", "common_name": "Chanterelles", "rank": "genus"}])
    client.cookies.set("device_id", "device-genera-roundtrip")

    added = client.post("/api/taxa/47348")
    assert added.status_code == 200
    assert added.json() == {"status": "added"}

    selected = client.get("/api/taxa/selected")
    assert selected.json() == [
        {
            "taxon_id": 47348,
            "name": "Cantharellus",
            "common_name": "Chanterelles",
            "rank": "genus",
            "icon": "cantharellus",
            "matched_name": None,
        }
    ]

    removed = client.delete("/api/taxa/47348")
    assert removed.status_code == 200
    assert removed.json() == {"status": "removed"}
    assert client.get("/api/taxa/selected").json() == []


def test_adding_an_unknown_taxon_is_a_404(client: TestClient) -> None:
    """A typo'd id must not silently narrow every ranking to nothing."""
    client.cookies.set("device_id", "device-genera-unknown00")
    assert client.post("/api/taxa/424242").status_code == 404
    assert client.get("/api/taxa/selected").json() == []


def test_adding_an_unsearchable_rank_is_a_404(client: TestClient, con: psycopg.Connection) -> None:
    """A section or variety is not a target: it would expand to nothing and blank every ranking."""
    upsert_taxa(con, [{"taxon_id": 9001, "name": "Amanita", "rank": "section"}])
    client.cookies.set("device_id", "device-genera-section00")
    assert client.post("/api/taxa/9001").status_code == 404


def test_selected_taxa_is_scoped_per_device(client: TestClient) -> None:
    client.cookies.set("device_id", "device-genera-aaaaaaaaaa")
    client.post(f"/api/taxa/{CHANT}")

    client.cookies.set("device_id", "device-genera-bbbbbbbbbb")
    assert client.get("/api/taxa/selected").json() == []


def test_destinations_defaults_to_selected_genera(client: TestClient) -> None:
    """The 'all' default now means this device's picks, or everything if none are picked."""
    client.cookies.set("device_id", "device-genera-filter000")
    client.post(f"/api/taxa/{CHANT}")

    response = client.get("/api/destinations", params={"months": "7"})
    assert response.status_code == 200
    body = response.json()
    assert body, "expected at least one ranked region"
    assert all(hit["taxon_id"] == CHANT for region in body for hit in region["species"])


def test_destinations_ranks_morel_region(client: TestClient) -> None:
    response = client.get("/api/destinations", params={"months": "4"})
    assert response.status_code == 200
    body = response.json()
    assert body, "expected at least one ranked region"
    assert body[0]["species"][0]["common_name"] == "Morels"


def test_destinations_carry_elevation_field_null_until_enriched(client: TestClient) -> None:
    # Fixture observations have no elevation_m, so the field is present but null (issue #36).
    body = client.get("/api/destinations", params={"months": "4"}).json()
    assert body and all("elevation_m" in region and region["elevation_m"] is None for region in body)


def test_destinations_report_region_mean_elevation(client: TestClient, con: psycopg.Connection) -> None:
    con.execute("UPDATE observations SET elevation_m = 900 WHERE quality_grade = 'research'")
    build_phenology(con, CELL)
    body = client.get("/api/destinations", params={"months": "4"}).json()
    assert body and all(region["elevation_m"] == 900 for region in body)


def test_destinations_bad_months_is_400(client: TestClient) -> None:
    response = client.get("/api/destinations", params={"months": "not-a-month"})
    assert response.status_code == 400


def test_destinations_out_of_range_month_is_400(client: TestClient) -> None:
    response = client.get("/api/destinations", params={"months": "13"})
    assert response.status_code == 400


def test_calendar_for_ranked_region(client: TestClient) -> None:
    region_id = client.get("/api/destinations", params={"months": "4"}).json()[0]["region_id"]
    response = client.get("/api/calendar", params={"region_id": region_id})
    assert response.status_code == 200
    body = response.json()
    assert "4" in body
    assert body["4"]["species"]["Morchella (Morels)"] == 10


def test_observation_photos_filters_by_license(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    region_id = client.get("/api/destinations", params={"months": "4"}).json()[0]["region_id"]
    obs_id = 1  # a Morel observation id from the `cfg` fixture (ids 1..10), in this region

    def fake_photos(ids: list[int]) -> dict[int, list[dict]]:
        return {
            obs_id: [
                {
                    "url": "https://static.inaturalist.org/photos/1/square.jpg",
                    "license_code": "cc-by",
                    "attribution": "(c) someone",
                },
                {
                    "url": "https://static.inaturalist.org/photos/2/square.jpg",
                    "license_code": "cc-by-nd",
                    "attribution": "(c) someone else",
                },
                {
                    "url": "https://static.inaturalist.org/photos/3/square.jpg",
                    "license_code": None,
                    "attribution": "all rights reserved",
                },
            ]
        }

    monkeypatch.setattr("foray.api.inat.photos_for_observations", fake_photos)
    # Explicit species scope: a device with no genus selection now defaults to "everything
    # nearby" (issue #79 Phase 2), not just this fixture's one configured species.
    response = client.get(
        "/api/observations/photos", params={"region_id": region_id, "species": str(MOREL), "months": "4"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["has_more"] is False
    observations = body["observations"]
    assert len(observations) == 10  # every Morel observation in the fixture is in this region
    target = next(obs for obs in observations if obs["id"] == obs_id)
    assert len(target["photos"]) == 1
    assert target["photos"][0]["license_code"] == "cc-by"
    others = [obs for obs in observations if obs["id"] != obs_id]
    assert all(obs["photos"] == [] for obs in others)


def test_observation_photos_filters_by_month(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("foray.api.inat.photos_for_observations", lambda ids: {})
    region_id = client.get("/api/destinations", params={"months": "4"}).json()[0]["region_id"]
    # Fixture Morels are all observed in April 2022 - a July filter must exclude them.
    response = client.get(
        "/api/observations/photos", params={"region_id": region_id, "species": str(MOREL), "months": "7"}
    )
    assert response.status_code == 200
    assert response.json() == {"observations": [], "has_more": False}


def test_observation_photos_weeks_window(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #312: under the "active now" sort the Photos tab passes `weeks`, which replaces the
    # month filter - the fixture's 2022 Morels drop out, a find from last week stays in.
    monkeypatch.setattr("foray.api.inat.photos_for_observations", lambda ids: {})
    recent = dt.date.today() - dt.timedelta(days=7)
    with con.cursor() as cur:
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, positional_accuracy) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (9101, MOREL, HOME_LAT, HOME_LNG, recent, recent.month, "research", 10),
        )
    region_id = client.get("/api/destinations", params={"months": "4"}).json()[0]["region_id"]
    response = client.get(
        "/api/observations/photos", params={"region_id": region_id, "species": str(MOREL), "weeks": 4}
    )
    assert response.status_code == 200
    assert [obs["id"] for obs in response.json()["observations"]] == [9101]


def test_observation_photos_bad_region_returns_empty(client: TestClient) -> None:
    response = client.get("/api/observations/photos", params={"region_id": "999_999"})
    assert response.status_code == 200
    assert response.json() == {"observations": [], "has_more": False}


def test_observation_photos_paginates_with_offset(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("foray.api.inat.photos_for_observations", lambda ids: {})
    # Fixture already has 10 Morel observations (ids 1-10) in this region/month - add 5 more so
    # the region's total (15) crosses the default page size (12).
    with con.cursor() as cur:
        cur.executemany(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, positional_accuracy) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (obs_id, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, 4, 15), 4, "research", 10)
                for obs_id in range(9001, 9006)
            ],
        )
    region_id = client.get("/api/destinations", params={"months": "4"}).json()[0]["region_id"]

    first_page = client.get(
        "/api/observations/photos", params={"region_id": region_id, "species": str(MOREL), "months": "4"}
    ).json()
    assert len(first_page["observations"]) == 12
    assert first_page["has_more"] is True

    second_page = client.get(
        "/api/observations/photos",
        params={"region_id": region_id, "species": str(MOREL), "months": "4", "offset": 12},
    ).json()
    assert len(second_page["observations"]) == 3
    assert second_page["has_more"] is False

    first_ids = {obs["id"] for obs in first_page["observations"]}
    second_ids = {obs["id"] for obs in second_page["observations"]}
    assert first_ids.isdisjoint(second_ids)


def test_alerts_empty_when_no_recent_observations(client: TestClient) -> None:
    # Fixture observations are dated 2022, well outside the default recent_weeks window.
    response = client.get("/api/alerts")
    assert response.status_code == 200
    assert response.json() == []


def test_precise_observations_empty_by_default(client: TestClient) -> None:
    # Fixture Morels have no `obscured` column set (NULL), so none qualify as known-precise.
    response = client.get("/api/observations/precise", params={"species": str(MOREL), "months": "4"})
    assert response.status_code == 200
    assert response.json() == []


def test_precise_observations_returns_unobscured_only(client: TestClient, con: psycopg.Connection) -> None:
    with con.cursor() as cur:
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, uri, obscured) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false)",
            (9001, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, 4, 15), 4, "research", "https://x/9001"),
        )
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, obscured) VALUES (%s, %s, %s, %s, %s, %s, %s, true)",
            (9002, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, 4, 15), 4, "research"),
        )
    response = client.get("/api/observations/precise", params={"species": str(MOREL), "months": "4"})
    assert response.status_code == 200
    body = response.json()
    assert [obs["id"] for obs in body] == [9001]
    assert body[0]["lat"] == pytest.approx(HOME_LAT)
    assert body[0]["name"] == "Morchella"
    assert body[0]["uri"] == "https://x/9001"


def test_precise_observations_by_latlng(client: TestClient, con: psycopg.Connection) -> None:
    with con.cursor() as cur:
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, uri, obscured) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false)",
            (9003, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, 4, 15), 4, "research", "https://x/9003"),
        )
    response = client.get(
        "/api/observations/precise",
        params={"species": str(MOREL), "months": "4", "lat": HOME_LAT, "lng": HOME_LNG, "radius_km": 5},
    )
    assert response.status_code == 200
    assert [obs["id"] for obs in response.json()] == [9003]


def test_precise_observations_by_latlng_empty(client: TestClient) -> None:
    response = client.get("/api/observations/precise", params={"lat": HOME_LAT, "lng": HOME_LNG})
    assert response.status_code == 200
    assert response.json() == []


def test_precise_observations_weeks_window(client: TestClient, con: psycopg.Connection) -> None:
    recent = dt.date.today() - dt.timedelta(days=3)
    with con.cursor() as cur:
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, obscured) VALUES (%s, %s, %s, %s, %s, %s, %s, false)",
            (9004, MOREL, HOME_LAT, HOME_LNG, recent, recent.month, "research"),
        )
        cur.execute(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month,"
            " quality_grade, obscured) VALUES (%s, %s, %s, %s, %s, %s, %s, false)",
            (9005, MOREL, HOME_LAT, HOME_LNG, dt.date(2022, recent.month, 1), recent.month, "research"),
        )
    response = client.get("/api/observations/precise", params={"species": str(MOREL), "weeks": 4})
    assert response.status_code == 200
    assert [obs["id"] for obs in response.json()] == [9004]


def test_precise_observations_rejects_nonpositive_weeks(client: TestClient) -> None:
    response = client.get("/api/observations/precise", params={"weeks": 0})
    assert response.status_code == 422


def test_precise_observations_requires_lat_lng_together(client: TestClient) -> None:
    response = client.get("/api/observations/precise", params={"lat": HOME_LAT})
    assert response.status_code == 400


def test_camps_requires_region_or_latlng(client: TestClient) -> None:
    response = client.get("/api/camps")
    assert response.status_code == 400


def test_camps_by_latlng_empty(client: TestClient) -> None:
    response = client.get("/api/camps", params={"lat": HOME_LAT, "lng": HOME_LNG})
    assert response.status_code == 200
    assert response.json() == []


def test_camps_limit_caps_the_results(client: TestClient, con: psycopg.Connection) -> None:
    upsert_campsites(
        con,
        [
            ("ridb:1", "Close", "campground", None, None, HOME_LAT + 0.01, HOME_LNG, "ridb", "u1", None, None, None),
            ("ridb:2", "Far", "campground", None, None, HOME_LAT + 0.05, HOME_LNG, "ridb", "u2", None, None, None),
        ],
    )
    response = client.get("/api/camps", params={"lat": HOME_LAT, "lng": HOME_LNG, "limit": 1})
    assert response.status_code == 200
    assert len(response.json()) == 1


def test_camps_carry_the_camp_type_and_the_pitches_folded_into_them(
    client: TestClient, con: psycopg.Connection
) -> None:
    upsert_campsites(
        con,
        [
            (
                "osm:way/1",
                "Riverside",
                "reported",
                None,
                None,
                HOME_LAT + 0.01,
                HOME_LNG,
                "osm",
                "u1",
                None,
                None,
                None,
                "rv",
            ),
            (
                "osm:node/1",
                "Camp pitch (OSM)",
                "reported",
                None,
                None,
                HOME_LAT + 0.0101,
                HOME_LNG,
                "osm",
                "u2",
                None,
                None,
                None,
                "pitch",
            ),
            # A type this build does not know is sent as unstated, never as a validation error.
            (
                "ridb:2",
                "Odd",
                "campground",
                None,
                None,
                HOME_LAT + 0.02,
                HOME_LNG,
                "ridb",
                "u3",
                None,
                None,
                None,
                "treehouse",
            ),
        ],
    )
    prune_duplicate_campsites_tiled(con)

    response = client.get("/api/camps", params={"lat": HOME_LAT, "lng": HOME_LNG})

    assert response.status_code == 200
    by_name = {site["name"]: site for site in response.json()}
    assert (by_name["Riverside"]["camp_type"], by_name["Riverside"]["pitch_count"]) == ("rv", 1)
    assert by_name["Odd"]["camp_type"] is None
    assert "Camp pitch (OSM)" not in by_name


def test_trails_by_latlng_empty(client: TestClient) -> None:
    response = client.get("/api/trails", params={"lat": HOME_LAT, "lng": HOME_LNG})
    assert response.status_code == 200
    assert response.json() == []


def test_trails_kind_and_limit_scope_the_results(client: TestClient, con: psycopg.Connection) -> None:
    trailhead = _parse_element(
        {"type": "node", "id": 1, "lat": HOME_LAT + 0.01, "lon": HOME_LNG, "tags": {"highway": "trailhead"}}
    )
    path = _parse_element(
        {
            "type": "way",
            "id": 2,
            "tags": {"highway": "path", "name": "Ridge"},
            "geometry": [{"lat": HOME_LAT + 0.02, "lon": HOME_LNG}, {"lat": HOME_LAT + 0.03, "lon": HOME_LNG}],
        }
    )
    assert trailhead is not None and path is not None
    upsert_trails(con, [trailhead, path])

    response = client.get("/api/trails", params={"lat": HOME_LAT, "lng": HOME_LNG, "kind": "trailhead"})
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["kind"] == "trailhead"

    response = client.get("/api/trails", params={"lat": HOME_LAT, "lng": HOME_LNG, "limit": 1})
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    # The list omits geometry - selecting a row fetches it from /api/trails/network.
    assert body[0]["geometry"] is None


def test_trail_network_404s_for_an_unknown_trailhead(client: TestClient) -> None:
    response = client.get("/api/trails/network", params={"trail_id": "osm:node/999"})
    assert response.status_code == 404


def test_trail_network_falls_back_to_nearest_cached_trail(client: TestClient, con: psycopg.Connection) -> None:
    trailhead = _parse_element(
        {"type": "node", "id": 1, "lat": HOME_LAT, "lon": HOME_LNG, "tags": {"highway": "trailhead"}}
    )
    nearby_path = _parse_element(
        {
            "type": "way",
            "id": 2,
            "tags": {"highway": "path", "name": "Nearby"},
            "geometry": [{"lat": HOME_LAT + 0.001, "lon": HOME_LNG}, {"lat": HOME_LAT + 0.002, "lon": HOME_LNG}],
        }
    )
    assert trailhead is not None and nearby_path is not None
    upsert_trails(con, [trailhead, nearby_path])

    # The autouse `_no_trail_network_lookup` fixture makes the live Overpass lookup return
    # nothing, exercising the nearest-cached fallback exactly like a real "trailhead not
    # topologically linked to any way/relation" case would.
    response = client.get("/api/trails/network", params={"trail_id": "osm:node/1"})
    assert response.status_code == 200
    body = response.json()
    assert body["authoritative"] is False
    assert body["trail"]["name"] == "Nearby"


def test_camps_bad_region_id_is_400(client: TestClient) -> None:
    response = client.get("/api/camps", params={"region_id": "not-a-region-id"})
    assert response.status_code == 400


def test_region_place_bad_region_id_is_400(client: TestClient) -> None:
    response = client.get("/api/destinations/not-a-region-id/place")
    assert response.status_code == 400


def test_region_place_network_failure_returns_null(client: TestClient) -> None:
    # The autouse `_no_place_geocode_network` fixture already makes geocode.notable_place_name
    # raise, exercising the "answer this request with no title, don't cache the failure" path.
    response = client.get("/api/destinations/8428f63ffffffff/place")
    assert response.status_code == 200
    assert response.json() == {"place_name": None}


def test_region_place_resolves_and_caches(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_notable_place_name(lat: float, lng: float, *, client: object = None) -> str:
        calls.append((lat, lng))
        return "Mt. Hood National Forest"

    monkeypatch.setattr("foray.api.geocode.notable_place_name", fake_notable_place_name)

    first = client.get("/api/destinations/8428f63ffffffff/place")
    second = client.get("/api/destinations/8428f63ffffffff/place")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"place_name": "Mt. Hood National Forest"}
    # Only the first request should have actually hit the (fake) geocoder - the second is a
    # cache hit from region_places.
    assert len(calls) == 1


def test_region_place_caches_a_negative_result(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_notable_place_name(lat: float, lng: float, *, client: object = None) -> None:
        calls.append((lat, lng))
        return None

    monkeypatch.setattr("foray.api.geocode.notable_place_name", fake_notable_place_name)

    first = client.get("/api/destinations/8428f63ffffffff/place")
    second = client.get("/api/destinations/8428f63ffffffff/place")

    assert first.json() == second.json() == {"place_name": None}
    assert len(calls) == 1


def test_region_places_batch_returns_only_cached(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_notable_place_name(lat: float, lng: float, *, client: object = None) -> str:
        return "Mt. Hood National Forest"

    monkeypatch.setattr("foray.api.geocode.notable_place_name", fake_notable_place_name)
    # Warm the cache for one region only.
    client.get("/api/destinations/8428f63ffffffff/place")

    response = client.get("/api/destinations/places", params={"region_ids": "8428f63ffffffff,8428889ffffffff"})

    assert response.status_code == 200
    # The uncached region is simply absent - the caller falls back to the per-region endpoint.
    assert response.json() == {"8428f63ffffffff": {"place_name": "Mt. Hood National Forest"}}


def test_region_places_batch_empty_ids_is_empty(client: TestClient) -> None:
    response = client.get("/api/destinations/places", params={"region_ids": " , "})
    assert response.status_code == 200
    assert response.json() == {}


def test_plan_route(client: TestClient) -> None:
    response = client.get("/api/plan", params={"months": "4", "require_free_camp": "false", "max_stops": 1})
    assert response.status_code == 200
    body = response.json()
    assert "stops" in body
    # No destination given -> the server auto-picks one rather than falling back to radial-only.
    assert body["start_lat"] == HOME_LAT
    assert body["start_lng"] == HOME_LNG
    assert body["auto_destination"] is True


def test_plan_route_explicit_start_and_destination(client: TestClient) -> None:
    # "lat,lng" strings resolve without a network call (foray.sources.geocode.resolve short-circuits
    # on a raw coordinate pair), so this covers the new params without mocking Nominatim.
    dest_lat, dest_lng = HOME_LAT + 1.0, HOME_LNG
    response = client.get(
        "/api/plan",
        params={
            "months": "4",
            "require_free_camp": "false",
            "start": f"{HOME_LAT},{HOME_LNG}",
            "destination": f"{dest_lat},{dest_lng}",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["start_lat"] == HOME_LAT
    assert body["destination_lat"] == dest_lat
    assert body["auto_destination"] is False
    assert body["destination_name"] is None


def test_plan_route_bad_destination_is_404(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolve(query: str) -> None:
        raise LookupError(f"no location found for {query!r}")

    monkeypatch.setattr("foray.api.geocode.resolve", fake_resolve)
    response = client.get("/api/plan", params={"destination": "nowhereville"})
    assert response.status_code == 404


def test_plan_route_accepts_as_many_waypoints_as_max_stops(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # "Choose stop point" freezes a whole planned trip (up to max_stops=20) into the shortlist,
    # so 20 waypoints must round-trip; 21 is over the cap.
    cells = list(dict.fromkeys(grid_cell(HOME_LAT + offset * 0.5, HOME_LNG, CELL).cell_id for offset in range(25)))
    assert len(cells) >= 21
    _capture_plan_route(monkeypatch)
    assert client.get("/api/plan", params={"waypoints": ",".join(cells[:20])}).status_code == 200
    assert client.get("/api/plan", params={"waypoints": ",".join(cells[:21])}).status_code == 422


def test_plan_route_rejects_malformed_waypoints(client: TestClient) -> None:
    assert client.get("/api/plan", params={"waypoints": "not-a-region"}).status_code == 422


def test_plan_route_rejects_out_of_range_waypoint(client: TestClient) -> None:
    # Not a valid H3 cell index (out of range) - must not reach the corridor bbox math.
    response = client.get("/api/plan", params={"waypoints": "9999999_9999999"})
    assert response.status_code == 422
    assert "valid coordinates" in response.text


def _capture_plan_route(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_plan_route(con, **kwargs):
        captured.update(kwargs)
        return TripPlan(
            start_lat=kwargs["start_lat"],
            start_lng=kwargs["start_lng"],
            destination_lat=kwargs["start_lat"],
            destination_lng=kwargs["start_lng"],
            destination_name=None,
            auto_destination=True,
            corridor_km=kwargs["corridor_km"],
            months=kwargs["months"],
            n_stops=0,
            total_drive_km=0.0,
            stops=[],
            skipped_unreachable=0,
        )

    monkeypatch.setattr("foray.api.scoring.plan_route", fake_plan_route)
    return captured


def test_plan_route_resolves_pins_to_cached_features(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #311: a pin names a cached camp/trail by id; the server resolves its point + name
    # (never trusting client-sent coordinates) and drops one whose feature isn't cached.
    upsert_campsites(
        con,
        [
            (
                "ridb:7",
                "Lost Lake CG",
                "campground",
                None,
                None,
                HOME_LAT + 0.01,
                HOME_LNG,
                "ridb",
                "u",
                None,
                None,
                None,
            )
        ],
    )
    home_cell = grid_cell(HOME_LAT, HOME_LNG, CELL).cell_id
    other_cell = grid_cell(HOME_LAT + 1, HOME_LNG, CELL).cell_id
    captured = _capture_plan_route(monkeypatch)
    response = client.get(
        "/api/plan",
        params={
            "waypoints": f"{home_cell},{other_cell}",
            "pin": [f"{home_cell}:camp:ridb:7", f"{other_cell}:trail:osm:way/404"],
        },
    )
    assert response.status_code == 200
    pins = captured["pins"]
    assert isinstance(pins, dict)
    assert set(pins) == {home_cell}  # the uncached trail pin falls back to the centroid
    pin = pins[home_cell]
    assert (pin.kind, pin.id, pin.name, pin.feature_kind) == ("camp", "ridb:7", "Lost Lake CG", "campground")
    assert pin.lat == pytest.approx(HOME_LAT + 0.01)


def _seed_forest_around_home(con: psycopg.Connection) -> None:
    ring = [
        [HOME_LNG - 0.2, HOME_LAT - 0.2],
        [HOME_LNG + 0.2, HOME_LAT - 0.2],
        [HOME_LNG + 0.2, HOME_LAT + 0.2],
        [HOME_LNG - 0.2, HOME_LAT + 0.2],
        [HOME_LNG - 0.2, HOME_LAT - 0.2],
    ]
    upsert_public_land(
        con,
        [
            (
                "usfs:9",
                "USFS",
                "Home NF",
                "usfs",
                "https://example.test",
                json.dumps({"type": "Polygon", "coordinates": [ring]}),
            )
        ],
    )


def test_land_lists_parcels_near_a_point(client: TestClient, con: psycopg.Connection) -> None:
    _seed_forest_around_home(con)
    response = client.get("/api/land", params={"lat": HOME_LAT, "lng": HOME_LNG})
    assert response.status_code == 200
    assert response.json() == [
        {"id": "usfs:9", "agency": "USFS", "unit": "Home NF", "url": "https://example.test", "distance_km": 0.0}
    ]


def test_plan_route_resolves_a_land_pin_to_the_parcel_entrance(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_forest_around_home(con)
    home_cell = grid_cell(HOME_LAT, HOME_LNG, CELL).cell_id
    captured = _capture_plan_route(monkeypatch)
    response = client.get("/api/plan", params={"waypoints": home_cell, "pin": f"{home_cell}:land:usfs:9"})
    assert response.status_code == 200
    pins = captured["pins"]
    assert isinstance(pins, dict)
    pin = pins[home_cell]
    # No cached roads/trails here, and the cell centre sits inside the forest: the fallback is the
    # nearest point on the boundary - never the interior reference point itself.
    assert (pin.kind, pin.name, pin.feature_kind) == ("land", "Home NF", "edge")
    centre_lat, centre_lng = grid_cell_center(home_cell)
    edge_offsets = [
        abs(pin.lat - (HOME_LAT - 0.2)),
        abs(pin.lat - (HOME_LAT + 0.2)),
        abs(pin.lng - (HOME_LNG - 0.2)),
        abs(pin.lng - (HOME_LNG + 0.2)),
    ]
    assert min(edge_offsets) == pytest.approx(0, abs=1e-6)
    assert (pin.lat, pin.lng) != pytest.approx((centre_lat, centre_lng), abs=1e-3)


def test_plan_route_survives_a_pin_lookup_timeout(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # A land entrance that hits the statement timeout drops just that pin (centroid fallback),
    # inside a savepoint so the rest of the plan's queries still run on a live transaction.
    def slow_resolve_pin(*args: object, **kwargs: object) -> None:
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    monkeypatch.setattr("foray.api.scoring.resolve_pin", slow_resolve_pin)
    captured = _capture_plan_route(monkeypatch)
    home_cell = grid_cell(HOME_LAT, HOME_LNG, CELL).cell_id
    response = client.get("/api/plan", params={"waypoints": home_cell, "pin": f"{home_cell}:land:blm:31"})
    assert response.status_code == 200
    assert captured["pins"] == {}


def test_plan_route_rejects_two_pins_for_one_waypoint(client: TestClient) -> None:
    home_cell = grid_cell(HOME_LAT, HOME_LNG, CELL).cell_id
    other_cell = grid_cell(HOME_LAT + 1, HOME_LNG, CELL).cell_id
    response = client.get(
        "/api/plan",
        params={
            "waypoints": f"{home_cell},{other_cell}",
            "pin": [f"{home_cell}:camp:ridb:7", f"{home_cell}:trail:osm:node/1"],
        },
    )
    assert response.status_code == 422
    assert "more than one pin" in response.text


@pytest.mark.parametrize(
    "bad_pin",
    ["{cell}", "{cell}:camp", "{cell}:camp:", "{cell}:parcel:blm:1", "not-a-waypoint:camp:ridb:7"],
)
def test_plan_route_rejects_malformed_pins(client: TestClient, bad_pin: str) -> None:
    home_cell = grid_cell(HOME_LAT, HOME_LNG, CELL).cell_id
    response = client.get("/api/plan", params={"waypoints": home_cell, "pin": bad_pin.format(cell=home_cell)})
    assert response.status_code == 422


def test_plan_route_geocode_network_failure_is_502_without_leaking_detail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_resolve(query: str) -> None:
        raise RuntimeError("connection reset by peer at 10.0.0.5:443")

    monkeypatch.setattr("foray.api.geocode.resolve", fake_resolve)
    response = client.get("/api/plan", params={"destination": "somewhere"})
    assert response.status_code == 502
    assert "10.0.0.5" not in response.text
    assert "connection reset" not in response.text


def test_plan_route_auto_pick_uses_device_home_radius(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_plan_route(con, **kwargs):
        captured.update(kwargs)
        return TripPlan(
            start_lat=kwargs["start_lat"],
            start_lng=kwargs["start_lng"],
            destination_lat=kwargs["start_lat"],
            destination_lng=kwargs["start_lng"],
            destination_name=None,
            auto_destination=True,
            corridor_km=kwargs["corridor_km"],
            months=kwargs["months"],
            n_stops=0,
            total_drive_km=0.0,
            stops=[],
            skipped_unreachable=0,
        )

    monkeypatch.setattr("foray.api.scoring.plan_route", fake_plan_route)
    response = client.get("/api/plan", params={"months": "4"})
    assert response.status_code == 200
    # The device's configured home radius (200, from the `cfg` fixture's Home), not
    # plan_route's own 300km default - auto-pick shouldn't silently ignore it.
    assert captured["auto_pick_radius_km"] == 200


def test_set_location_by_latlng(client: TestClient) -> None:
    response = client.post("/api/location", json={"lat": 40.0, "lng": -105.0, "radius_km": 100})
    assert response.status_code == 200
    body = response.json()
    assert body["home"]["lat"] == 40.0
    assert "needs_refresh" not in body


def test_set_location_returns_home(client: TestClient) -> None:
    response = client.post("/api/location", json={"lat": HOME_LAT, "lng": HOME_LNG, "radius_km": 50})
    assert response.status_code == 200
    body = response.json()
    assert body["home"]["lat"] == HOME_LAT
    assert "needs_refresh" not in body


def test_set_location_requires_query_or_latlng(client: TestClient) -> None:
    response = client.post("/api/location", json={})
    assert response.status_code == 400


def test_set_location_latlng_reverse_geocodes_when_name_omitted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foray.sources.geocode import Location

    def fake_reverse(lat: float, lng: float, *, client: object = None) -> Location:
        return Location(name="Boulder, Colorado, USA", lat=lat, lng=lng)

    monkeypatch.setattr("foray.api.geocode.reverse", fake_reverse)
    response = client.post("/api/location", json={"lat": 40.0, "lng": -105.0})
    assert response.status_code == 200
    assert response.json()["home"]["name"] == "Boulder, Colorado, USA"


def test_set_location_latlng_falls_back_to_coords_when_reverse_geocode_fails(client: TestClient) -> None:
    # The autouse `_no_reverse_geocode_network` fixture already makes `geocode.reverse` raise -
    # this asserts the fallback behavior that failure should produce, not just that it's mocked.
    response = client.post("/api/location", json={"lat": 40.0, "lng": -105.0})
    assert response.status_code == 200
    assert response.json()["home"]["name"] == "40.0000, -105.0000"


def test_set_location_latlng_client_name_skips_reverse_geocode(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_if_called(lat: float, lng: float, *, client: object = None) -> None:
        raise AssertionError("geocode.reverse should not be called when a name is supplied")

    monkeypatch.setattr("foray.api.geocode.reverse", fail_if_called)
    response = client.post("/api/location", json={"lat": 40.0, "lng": -105.0, "name": "My spot"})
    assert response.status_code == 200
    assert response.json()["home"]["name"] == "My spot"


def test_location_search_returns_suggestions(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from foray.sources.geocode import Location

    def fake_suggest(query: str, *, limit: int = 5, client: object = None) -> list[Location]:
        assert query == "Bend"
        return [Location(name="Bend, Oregon", lat=44.06, lng=-121.31)]

    monkeypatch.setattr("foray.api.geocode.suggest", fake_suggest)
    response = client.get("/api/location/search", params={"q": "Bend"})
    assert response.status_code == 200
    assert response.json() == [{"name": "Bend, Oregon", "lat": 44.06, "lng": -121.31}]


def test_location_search_degrades_to_empty_list_on_geocoder_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    def boom(query: str, *, limit: int = 5, client: object = None) -> list[object]:
        raise httpx.ConnectError("nominatim unreachable")

    monkeypatch.setattr("foray.api.geocode.suggest", boom)
    response = client.get("/api/location/search", params={"q": "anywhere"})
    assert response.status_code == 200
    assert response.json() == []


def test_config_sets_device_id_cookie_on_first_visit(client: TestClient) -> None:
    response = client.get("/api/config")
    assert response.status_code == 200
    assert "device_id" in response.cookies


def test_config_does_not_set_cookie_when_device_id_already_present(client: TestClient) -> None:
    client.cookies.set("device_id", "existing-device-id")
    response = client.get("/api/config")
    assert response.status_code == 200
    assert "device_id" not in response.cookies


def test_config_falls_back_to_default_home_for_unknown_device(client: TestClient) -> None:
    client.cookies.set("device_id", "never-seen-before")
    response = client.get("/api/config")
    assert response.status_code == 200
    assert response.json()["home"]["name"] == "Home"


def test_config_rejects_malformed_device_id_cookie(client: TestClient) -> None:
    """A hand-crafted/too-short cookie value is treated as absent, not trusted as-is."""
    client.cookies.set("device_id", "too-short")
    response = client.get("/api/config")
    assert response.status_code == 200
    assert "device_id" in response.cookies
    assert response.cookies["device_id"] != "too-short"


def test_config_cookie_is_secure_behind_https_proxy(client: TestClient) -> None:
    """Cloudflare terminates TLS and proxies over plain HTTP; trust X-Forwarded-Proto for Secure."""
    response = client.get("/api/config", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 200
    set_cookie = response.headers.get("set-cookie", "")
    assert "; secure" in set_cookie.lower()
    assert "strict-transport-security" in response.headers


def test_config_cookie_is_not_secure_over_plain_http(client: TestClient) -> None:
    """Local dev (no proxy in front) should still get a cookie that persists over plain HTTP."""
    response = client.get("/api/config")
    assert response.status_code == 200
    set_cookie = response.headers.get("set-cookie", "")
    assert "; secure" not in set_cookie.lower()
    # HSTS over plain HTTP is a no-op for browsers and just confusing to send - Copilot
    # review caught this: only emit it when the client-facing scheme is actually HTTPS.
    assert "strict-transport-security" not in response.headers


def test_location_is_scoped_per_device(client: TestClient) -> None:
    """Two different device-id cookies must not see or stomp each other's saved home."""
    client.cookies.set("device_id", "test-device-aaaaaaaaaaaaaaaaaaaa")
    set_a = client.post("/api/location", json={"lat": 10.0, "lng": 20.0, "radius_km": 50})
    assert set_a.status_code == 200
    assert set_a.json()["home"]["lat"] == 10.0

    client.cookies.set("device_id", "test-device-bbbbbbbbbbbbbbbbbbbb")
    set_b = client.post("/api/location", json={"lat": 30.0, "lng": 40.0, "radius_km": 75})
    assert set_b.status_code == 200
    assert set_b.json()["home"]["lat"] == 30.0

    # Device A's saved home is unaffected by device B's write.
    client.cookies.set("device_id", "test-device-aaaaaaaaaaaaaaaaaaaa")
    get_a = client.get("/api/config")
    assert get_a.json()["home"]["lat"] == 10.0
    assert get_a.json()["home"]["radius_km"] == 50

    client.cookies.set("device_id", "test-device-bbbbbbbbbbbbbbbbbbbb")
    get_b = client.get("/api/config")
    assert get_b.json()["home"]["lat"] == 30.0
    assert get_b.json()["home"]["radius_km"] == 75

    # A device that never saved a location still gets the default, not another device's home.
    client.cookies.set("device_id", "test-device-cccccccccccccccccc")
    get_unknown = client.get("/api/config")
    assert get_unknown.json()["home"]["name"] == "Home"


def test_delete_location_reverts_to_default_home(client: TestClient) -> None:
    """Issue #81: a visitor can delete their saved override outright."""
    client.cookies.set("device_id", "test-device-cccccccccccccccccc")
    set_response = client.post("/api/location", json={"lat": 10.0, "lng": 20.0, "radius_km": 50})
    assert set_response.status_code == 200

    delete_response = client.delete("/api/location")
    assert delete_response.status_code == 200
    assert delete_response.json()["status"] == "deleted"

    get_response = client.get("/api/config")
    assert get_response.json()["home"]["name"] == "Home"


def test_delete_location_is_scoped_per_device(client: TestClient) -> None:
    """Deleting device A's saved location must not touch device B's."""
    client.cookies.set("device_id", "test-device-dddddddddddddddddd")
    client.post("/api/location", json={"lat": 10.0, "lng": 20.0, "radius_km": 50})

    client.cookies.set("device_id", "test-device-eeeeeeeeeeeeeeeeeeee")
    client.post("/api/location", json={"lat": 30.0, "lng": 40.0, "radius_km": 75})
    client.delete("/api/location")

    client.cookies.set("device_id", "test-device-dddddddddddddddddd")
    get_response = client.get("/api/config")
    assert get_response.json()["home"]["lat"] == 10.0


def test_post_location_rejects_oversized_body(client: TestClient) -> None:
    """Issue #82: app-level backstop below Cloudflare's 100MB edge cap."""
    oversized_query = "x" * (64 * 1024)
    response = client.post("/api/location", json={"query": oversized_query})
    assert response.status_code == 413


def test_destinations_uses_per_device_home(client: TestClient) -> None:
    """A device with no saved override still ranks by the default home (existing behavior)."""
    client.cookies.set("device_id", "device-destinations")
    response = client.get("/api/destinations", params={"months": "4"})
    assert response.status_code == 200
    body = response.json()
    assert body, "expected at least one ranked region"


def test_refresh_rejects_unknown_target(client: TestClient) -> None:
    response = client.post("/api/refresh", params={"target": "bogus"})
    assert response.status_code == 400


def test_cancel_refresh_when_idle(client: TestClient) -> None:
    response = client.delete("/api/refresh")
    assert response.status_code == 200
    assert response.json() == {"status": "idle"}


def _wait_for_idle(client: TestClient) -> None:
    for _ in range(100):
        if not client.get("/api/config").json()["refreshing"]:
            return
        time.sleep(0.05)
    pytest.fail("refresh did not finish in time")


def _block_until_released(
    monkeypatch: pytest.MonkeyPatch, owner: object, attr: str
) -> tuple[threading.Event, threading.Event]:
    """Replace the ingest step ``owner.attr`` with one that waits for a release, so a test can
    look at the API mid-refresh. Returns ``(started, release)``."""
    started = threading.Event()
    release = threading.Event()

    def blocked(*args: object, **kwargs: object) -> None:
        started.set()
        release.wait(5)

    monkeypatch.setattr(owner, attr, blocked)
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)
    return started, release


def test_layer_refresh_does_not_block_reads(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Toggling BLM / Forest Service land on runs a land-only refresh. It never rebuilds
    # phenology, so destinations (and the observations they carry) must keep loading - they
    # used to 409 for the whole PAD-US fetch, emptying the map.
    started, release = _block_until_released(monkeypatch, land_source, "ingest_public_land")
    assert client.post("/api/refresh", params={"target": "land"}).status_code == 200
    try:
        assert started.wait(5)
        config = client.get("/api/config").json()
        assert (config["refreshing"], config["rebuilding_phenology"]) == (True, False)
        assert client.get("/api/destinations", params={"months": "4"}).status_code == 200
    finally:
        release.set()
    _wait_for_idle(client)


def test_mushroom_refresh_still_blocks_reads(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = _block_until_released(monkeypatch, refresh_module, "ingest")
    assert client.post("/api/refresh", params={"target": "mushrooms"}).status_code == 200
    try:
        assert started.wait(5)
        assert client.get("/api/config").json()["rebuilding_phenology"] is True
        assert client.get("/api/destinations", params={"months": "4"}).status_code == 409
    finally:
        release.set()
    _wait_for_idle(client)
    assert client.get("/api/config").json()["rebuilding_phenology"] is False


def test_refresh_rate_limits_repeat_triggers_from_same_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A client can't hammer /api/refresh (and the upstream iNat/RIDB calls behind it)."""
    monkeypatch.setattr("foray.refresh.ingest", lambda *args, **kwargs: None)
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)

    started = client.post("/api/refresh", params={"target": "mushrooms"})
    assert started.status_code == 200
    _wait_for_idle(client)

    again = client.post("/api/refresh", params={"target": "mushrooms"})
    assert again.status_code == 429
    assert "retry-after" in {key.lower() for key in again.headers}


def test_refresh_rate_limit_is_scoped_per_client_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloudflare's CF-Connecting-IP is trusted for the rate-limit key, not a shared bucket."""
    monkeypatch.setattr("foray.refresh.ingest", lambda *args, **kwargs: None)
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)

    started = client.post("/api/refresh", params={"target": "mushrooms"}, headers={"cf-connecting-ip": "10.0.0.1"})
    assert started.status_code == 200
    _wait_for_idle(client)

    other_ip = client.post("/api/refresh", params={"target": "mushrooms"}, headers={"cf-connecting-ip": "10.0.0.2"})
    assert other_ip.status_code == 200
    _wait_for_idle(client)


def test_refresh_ignores_malformed_cf_connecting_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bogus CF-Connecting-IP value must not let a caller dodge the rate limit."""
    monkeypatch.setattr("foray.refresh.ingest", lambda *args, **kwargs: None)
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)

    bogus_ip = "not-an-ip"
    started = client.post("/api/refresh", params={"target": "mushrooms"}, headers={"cf-connecting-ip": bogus_ip})
    assert started.status_code == 200
    _wait_for_idle(client)

    again = client.post("/api/refresh", params={"target": "mushrooms"}, headers={"cf-connecting-ip": bogus_ip})
    assert again.status_code == 429


def test_refresh_concurrent_requests_start_only_one(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for #88: concurrent POSTs must not both pass the check-then-act guard and
    launch overlapping refresh threads."""
    call_count = 0
    call_lock = threading.Lock()
    release = threading.Event()

    def fake_ingest(cfg: Settings, db: psycopg.Connection, **kwargs: object) -> None:
        nonlocal call_count
        with call_lock:
            call_count += 1
        # Block until every concurrent request has had a chance to race the guard, so the
        # window the original bug needed to slip through is actually exercised.
        release.wait(timeout=5)

    monkeypatch.setattr("foray.refresh.ingest", fake_ingest)
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)

    statuses: list[int] = []
    statuses_lock = threading.Lock()

    def fire() -> None:
        response = client.post("/api/refresh", params={"target": "mushrooms"})
        with statuses_lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=fire) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    release.set()
    _wait_for_idle(client)

    assert call_count == 1, "ingest ran more than once - the check-then-act race reopened"
    assert statuses == [200] * 5


def test_refresh_ingests_around_calling_devices_home(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: refresh must use the calling device's saved home, not the env-default home."""
    captured_homes: list[Home] = []

    def fake_ingest(cfg: Settings, db: psycopg.Connection, **kwargs: object) -> None:
        captured_homes.append(cfg.home)

    monkeypatch.setattr("foray.refresh.ingest", fake_ingest)
    # The assertion only cares which Home was threaded into ingest - stub out the real
    # phenology rebuild (DDL + aggregation) too, so the test doesn't depend on that work
    # finishing within the polling window below on a slower machine/CI.
    monkeypatch.setattr("foray.scoring.build_phenology", lambda *args, **kwargs: None)

    client.cookies.set("device_id", "test-device-refresh-own-home")
    saved = client.post(
        "/api/location",
        json={"lat": 40.0, "lng": -105.0, "name": "Boulder", "radius_km": 50},
    )
    assert saved.status_code == 200

    started = client.post("/api/refresh", params={"target": "mushrooms"})
    assert started.status_code == 200
    assert started.json() == {"status": "started"}

    for _ in range(100):
        if not client.get("/api/config").json()["refreshing"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("refresh did not finish in time")

    assert len(captured_homes) == 1
    assert captured_homes[0].name == "Boulder"
    assert captured_homes[0].lat == 40.0
    assert captured_homes[0].lng == -105.0


def test_index_serves_built_frontend_or_hint(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code in (200, 503)
    assert "Foray Planner" in response.text or "<!doctype html>" in response.text.lower()


def test_index_is_revalidated_so_a_deploy_cannot_leave_a_stale_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The page names hashed asset files that a deploy removes, so it must never be reused unchecked."""
    (tmp_path / "index.html").write_text("<!doctype html><title>Foray Planner</title>")
    monkeypatch.setattr("foray.api.routes.index.DIST", tmp_path)

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


def test_get_coverage_reports_latest_run_not_a_cumulative_sum(client: TestClient, con: psycopg.Connection) -> None:
    """issue #79 Phase 4: ingest_region() writes one obs:fungi:place:{id}:{window} row per
    incremental run (overlapping windows), plus a pre-Phase-4 database may still carry old
    per-taxon obs:{taxon_id}:place:{id}:{window} rows. Neither should be summed together -
    the response should reflect only the latest obs:fungi run for that region."""
    place_id = 46  # Washington, in Settings' default 50-state coverage list
    con.execute(
        "INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now() - interval '1 day', %s)",
        [f"obs:fungi:place:{place_id}:2024-01-01:2024-06-01", 100],
    )
    con.execute(
        "INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now(), %s)",
        [f"obs:fungi:place:{place_id}:2024-05-25:2024-06-08", 40],
    )
    # A legacy pre-Phase-4 per-taxon key for the same place - must not be counted at all.
    con.execute(
        "INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now(), %s)",
        [f"obs:111:place:{place_id}:2024-01-01:2024-06-01", 9999],
    )

    response = client.get("/api/coverage")
    assert response.status_code == 200
    body = response.json()
    washington = next(region for region in body if region["place_id"] == place_id)
    assert washington["observations_ingested"] == 40


def test_healthz_is_always_ok_with_no_db_dependency(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_data_reports_stale_with_an_empty_ingest_log(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RIDB_API_KEY", raising=False)
    response = client.get("/healthz/data")
    assert response.status_code == 503
    body = response.json()
    assert body["ok"] is False
    assert all(layer["stale"] for layer in body["layers"])
    # camps is dropped entirely (not just stale) when RIDB_API_KEY is unset - a
    # documented-optional source, not a freshness problem.
    assert {layer["layer"] for layer in body["layers"]} == {
        "observations",
        "land",
        "trails",
        "dispersed",
        "fire",
        "precip",
    }


def test_healthz_data_includes_camps_when_ridb_key_is_set(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RIDB_API_KEY", "test-key")
    response = client.get("/healthz/data")
    layer_names = {layer["layer"] for layer in response.json()["layers"]}
    assert "camps" in layer_names


def test_healthz_data_fire_and_precip_are_non_blocking(client: TestClient, con: psycopg.Connection) -> None:
    # fire/precip aren't scheduled in prod cron yet (#332 PR 2) - they must report stale
    # without forcing a 503 on an otherwise-healthy deployment.
    for prefix in ("obs:fungi:place:1:x", "land:coverage", "trails:place:1:q1", "dispersed:place:1:v1"):
        con.execute("INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now(), 1)", [prefix])

    response = client.get("/healthz/data")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    stale_by_layer = {layer["layer"]: layer["stale"] for layer in body["layers"]}
    assert stale_by_layer["fire"] is True
    assert stale_by_layer["precip"] is True


def test_healthz_data_ok_when_every_layer_is_fresh(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RIDB_API_KEY", "test-key")
    for prefix in (
        "obs:fungi:place:1:x",
        "land:coverage",
        "trails:place:1:q1",
        "camps:coverage:v1",
        "dispersed:place:1:v1",
    ):
        con.execute("INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now(), 1)", [prefix])
    for job in ("fire", "refresh-precip"):
        con.execute(
            "INSERT INTO job_runs (job, started_at, ended_at, status) VALUES (%s, now(), now(), 'ok')",
            [job],
        )

    response = client.get("/healthz/data")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert all(not layer["stale"] for layer in body["layers"])


def _age_ingest_log(con: psycopg.Connection, key: str, days: int) -> None:
    con.execute(
        "INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now() - make_interval(days => %s), 1)",
        [key, days],
    )


def test_healthz_data_one_shot_layer_is_fresh_when_its_weekly_job_ran(
    client: TestClient, con: psycopg.Connection
) -> None:
    """Land and dispersed ingests are one-shot per query version: the weekly job runs, finds its
    versioned key already in ingest_log and skips, so the log's timestamp never advances. A recent
    successful run of the job must count as the layer being current."""
    _age_ingest_log(con, "land:coverage:v2", 60)
    _age_ingest_log(con, "dispersed:place:1:v2", 60)
    for job in ("layers-land", "dispersed-coverage"):
        con.execute("INSERT INTO job_runs (job, started_at, ended_at, status) VALUES (%s, now(), now(), 'ok')", [job])

    layers = {layer["layer"]: layer for layer in client.get("/healthz/data").json()["layers"]}

    assert layers["land"]["stale"] is False
    assert layers["dispersed"]["stale"] is False


def test_healthz_data_one_shot_layer_stays_stale_when_its_job_only_failed(
    client: TestClient, con: psycopg.Connection
) -> None:
    _age_ingest_log(con, "land:coverage:v2", 60)
    con.execute(
        "INSERT INTO job_runs (job, started_at, ended_at, status) VALUES ('layers-land', now(), now(), 'error')"
    )

    layers = {layer["layer"]: layer for layer in client.get("/healthz/data").json()["layers"]}

    assert layers["land"]["stale"] is True


def test_healthz_data_reports_the_newer_of_the_ingest_log_and_the_job_run(
    client: TestClient, con: psycopg.Connection
) -> None:
    _age_ingest_log(con, "land:coverage:v2", 1)
    con.execute(
        "INSERT INTO job_runs (job, started_at, ended_at, status) "
        "VALUES ('layers-land', now() - interval '10 days', now() - interval '10 days', 'ok')"
    )

    layers = {layer["layer"]: layer for layer in client.get("/healthz/data").json()["layers"]}

    assert layers["land"]["stale"] is False
    last_success = dt.datetime.fromisoformat(layers["land"]["last_success"])
    assert dt.datetime.now(dt.UTC) - last_success < dt.timedelta(days=2)


def test_healthz_data_omits_bulk_stage_layers_when_spaces_unconfigured(client: TestClient) -> None:
    # Spaces isn't configured in the `cfg` fixture (issue #357) - an unconfigured optional
    # dependency, matching the `camps`/`RIDB_API_KEY` pattern, not a freshness problem to report.
    response = client.get("/healthz/data")
    layer_names = {layer["layer"] for layer in response.json()["layers"]}
    assert not any(name.startswith("bulk-stage:") for name in layer_names)


@pytest.fixture
def spaces_client(cfg: Settings) -> Iterator[TestClient]:
    from foray.config import Spaces

    cfg_with_spaces = cfg.model_copy(
        update={"spaces": Spaces(access_key_id="key", secret_access_key="secret", bucket="bucket")}
    )
    with TestClient(create_app(cfg_with_spaces)) as client:
        yield client


def test_healthz_data_flags_a_bulk_source_with_no_published_snapshot(
    spaces_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("foray.api.routes.health.latest_snapshot_date", lambda cfg, source: None)
    response = spaces_client.get("/healthz/data")
    assert response.status_code == 503
    by_layer = {layer["layer"]: layer for layer in response.json()["layers"]}
    assert by_layer["bulk-stage:inat"]["stale"] is True
    assert by_layer["bulk-stage:inat"]["last_success"] is None
    assert by_layer["bulk-stage:inat"]["blocking"] is True


def test_healthz_data_flags_a_bulk_source_with_a_stale_snapshot(
    spaces_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_date = (dt.datetime.now(dt.UTC) - dt.timedelta(days=30)).date()
    monkeypatch.setattr("foray.api.routes.health.latest_snapshot_date", lambda cfg, source: old_date)
    response = spaces_client.get("/healthz/data")
    by_layer = {layer["layer"]: layer for layer in response.json()["layers"]}
    assert by_layer["bulk-stage:ridb"]["stale"] is True


def test_healthz_data_bulk_source_fresh_when_recently_staged(
    spaces_client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    recent_date = dt.datetime.now(dt.UTC).date()
    monkeypatch.setattr("foray.api.routes.health.latest_snapshot_date", lambda cfg, source: recent_date)
    monkeypatch.setenv("RIDB_API_KEY", "test-key")
    for prefix in (
        "obs:fungi:place:1:x",
        "land:coverage",
        "trails:place:1:q1",
        "camps:coverage:v1",
        "dispersed:place:1:v1",
    ):
        con.execute("INSERT INTO ingest_log (key, fetched_at, row_count) VALUES (%s, now(), 1)", [prefix])
    for job in ("fire", "refresh-precip"):
        con.execute(
            "INSERT INTO job_runs (job, started_at, ended_at, status) VALUES (%s, now(), now(), 'ok')",
            [job],
        )

    response = spaces_client.get("/healthz/data")

    assert response.status_code == 200
    by_layer = {layer["layer"]: layer for layer in response.json()["layers"]}
    assert by_layer["bulk-stage:inat"]["stale"] is False
    assert by_layer["bulk-stage:usfs_trails"]["stale"] is False


def test_healthz_backlog_reports_zero_depth_with_no_queue(client: TestClient) -> None:
    response = client.get("/healthz/backlog")
    assert response.status_code == 200
    body = response.json()
    assert {row["kind"] for row in body} == {"elevation"}
    assert all(row["backlog"] == 0 for row in body)
    assert all(row["drain_rate_per_hour"] is None for row in body)


def test_healthz_backlog_reflects_queue_depth_and_drain_rate(client: TestClient, con: psycopg.Connection) -> None:
    con.execute("INSERT INTO backfill_queue (kind, obs_id, priority) VALUES ('elevation', 1, 5), ('elevation', 2, 3)")
    con.execute(
        "INSERT INTO job_runs (job, started_at, ended_at, status, rows, duration_ms) VALUES "
        "('elevation-backfill-dem', now(), now(), 'ok', 100, 3600000)"
    )

    response = client.get("/healthz/backlog")

    assert response.status_code == 200
    by_kind = {row["kind"]: row for row in response.json()}
    assert by_kind["elevation"]["backlog"] == 2
    assert by_kind["elevation"]["drain_rate_per_hour"] == pytest.approx(100.0)


def test_metrics_returns_prometheus_text_exposition(client: TestClient) -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "# TYPE foray_layer_stale gauge" in body
    assert "# TYPE foray_backlog_depth gauge" in body
    assert "# TYPE foray_job_runs_total counter" in body


def test_metrics_reports_job_run_counts_and_latest_duration(client: TestClient, con: psycopg.Connection) -> None:
    # The error run also carries a nonzero http_429_count - a job with 429s recorded under more
    # than one status previously emitted two foray_job_http_429_total samples for the same
    # {job="fire"} label set (Copilot review catch, PR #371); this exercises that the two rows
    # collapse into one summed sample instead.
    con.execute(
        "INSERT INTO job_runs (job, started_at, ended_at, status, rows, duration_ms, http_429_count) VALUES "
        "('fire', now() - interval '2 hours', now() - interval '2 hours', 'ok', 50, 4000, 3), "
        "('fire', now(), now(), 'error', NULL, NULL, 2)"
    )

    body = client.get("/metrics").text

    assert 'foray_job_runs_total{job="fire",status="ok"} 1.0' in body
    assert 'foray_job_runs_total{job="fire",status="error"} 1.0' in body
    assert body.count('foray_job_http_429_total{job="fire"}') == 1
    assert 'foray_job_http_429_total{job="fire"} 5.0' in body
    assert 'foray_job_last_duration_seconds{job="fire"} 4.0' in body
    assert 'foray_job_last_rows{job="fire"} 50.0' in body


def test_metrics_reports_backlog_depth_and_drain_rate(client: TestClient, con: psycopg.Connection) -> None:
    con.execute("INSERT INTO backfill_queue (kind, obs_id, priority) VALUES ('elevation', 1, 5), ('elevation', 2, 3)")
    con.execute(
        "INSERT INTO job_runs (job, started_at, ended_at, status, rows, duration_ms) VALUES "
        "('elevation-backfill-dem', now(), now(), 'ok', 100, 3600000)"
    )

    body = client.get("/metrics").text

    assert 'foray_backlog_depth{kind="elevation"} 2.0' in body
    assert 'foray_backlog_drain_rate_per_hour{kind="elevation"} 100.0' in body


def test_metrics_reports_layer_age_and_staleness(client: TestClient, con: psycopg.Connection) -> None:
    con.execute("INSERT INTO ingest_log (key, fetched_at, row_count) VALUES ('land:coverage', now(), 1)")

    body = client.get("/metrics").text

    assert 'foray_layer_stale{layer="land"} 0.0' in body
    assert 'foray_layer_stale{layer="observations"} 1.0' in body
    assert 'foray_layer_age_seconds{layer="observations"}' not in body
    layer_age_line = next(
        line for line in body.splitlines() if line.startswith('foray_layer_age_seconds{layer="land"}')
    )
    assert float(layer_age_line.split()[-1]) < 5.0


def _photo(number: int, license_code: str | None) -> dict:
    return {
        "url": f"https://static.inaturalist.org/photos/{number}/square.jpg",
        "license_code": license_code,
        "attribution": f"(c) person {number}",
    }


def test_observation_thumbnail_fetches_once_then_serves_the_cache(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = FALSE WHERE id = 1")
    calls: list[list[int]] = []

    def fake_photos(ids: list[int]) -> dict[int, list[dict]]:
        calls.append(ids)
        return {1: [_photo(9, None), _photo(10, "cc-by-nc")]}

    monkeypatch.setattr("foray.api.routes.destinations.inat.photos_for_observations", fake_photos)
    first = client.get("/api/observations/1/thumbnail")
    assert first.status_code == 200
    assert first.json() == {
        "url": "https://static.inaturalist.org/photos/10/small.jpg",
        "attribution": "(c) person 10",
        "license_code": "cc-by-nc",
    }
    assert client.get("/api/observations/1/thumbnail").json() == first.json()
    assert calls == [[1]]  # the second request came from observation_thumbnails


def test_observation_thumbnail_caches_no_displayable_photo(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = FALSE WHERE id = 2")
    calls: list[list[int]] = []

    def fake_photos(ids: list[int]) -> dict[int, list[dict]]:
        calls.append(ids)
        return {2: [_photo(11, "cc-by-nd")]}

    monkeypatch.setattr("foray.api.routes.destinations.inat.photos_for_observations", fake_photos)
    assert client.get("/api/observations/2/thumbnail").json() is None
    assert client.get("/api/observations/2/thumbnail").json() is None
    assert calls == [[2]]


def test_observation_thumbnail_only_serves_cached_precise_observations(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = TRUE WHERE id = 3")
    monkeypatch.setattr(
        "foray.api.routes.destinations.inat.photos_for_observations",
        lambda ids: pytest.fail("must not reach iNat"),
    )
    assert client.get("/api/observations/3/thumbnail").status_code == 404  # obscured
    assert client.get("/api/observations/999999/thumbnail").status_code == 404  # not cached


def test_observation_thumbnails_batch_fetches_missing_together_and_caches(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = FALSE WHERE id IN (1, 2, 4)")
    con.execute("UPDATE observations SET obscured = TRUE WHERE id = 3")
    calls: list[list[int]] = []

    def fake_photos(ids: list[int]) -> dict[int, list[dict]]:
        calls.append(ids)
        return {1: [_photo(10, "cc-by-nc")], 2: [_photo(11, "cc-by-nd")]}

    monkeypatch.setattr("foray.api.routes.destinations.inat.photos_for_observations", fake_photos)
    body = {"ids": [1, 2, 3, 999999, 1]}  # obscured, uncached and duplicate ids are dropped
    first = client.post("/api/observations/thumbnails", json=body)
    assert first.status_code == 200
    assert first.json() == {
        "thumbnails": {
            "1": {
                "url": "https://static.inaturalist.org/photos/10/small.jpg",
                "attribution": "(c) person 10",
                "license_code": "cc-by-nc",
            },
            "2": None,  # only a no-derivatives photo: cached as "no photo"
        }
    }
    assert calls == [[1, 2]]  # one lookup for the whole batch
    assert client.post("/api/observations/thumbnails", json=body).json() == first.json()
    assert calls == [[1, 2]]  # the repeat came from observation_thumbnails
    # The per-pin endpoint now answers from the same cache.
    assert client.get("/api/observations/1/thumbnail").json()["license_code"] == "cc-by-nc"
    assert calls == [[1, 2]]


def test_observation_thumbnails_batch_omits_ids_when_inat_is_unavailable(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = FALSE WHERE id = 1")

    def failing_photos(ids: list[int]) -> dict[int, list[dict]]:
        raise inat.InatQuotaExceeded(60.0)

    monkeypatch.setattr("foray.api.routes.destinations.inat.photos_for_observations", failing_photos)
    response = client.post("/api/observations/thumbnails", json={"ids": [1]})
    assert response.status_code == 200
    assert response.json() == {"thumbnails": {}}  # left for the per-pin endpoint to retry


def test_observation_thumbnails_batch_is_bounded(client: TestClient) -> None:
    too_many = list(range(1, 302))
    assert client.post("/api/observations/thumbnails", json={"ids": too_many}).status_code == 422


def test_observation_thumbnails_batch_does_not_wait_when_another_prefetch_is_running(
    client: TestClient, con: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    con.execute("UPDATE observations SET obscured = FALSE WHERE id IN (1, 2)")
    monkeypatch.setattr(
        "foray.api.routes.destinations.inat.photos_for_observations",
        lambda ids: pytest.fail("a busy prefetch must not queue behind the lock or reach iNat"),
    )
    state = client.app.state.foray  # the AppState create_app() attached
    with state.thumbnail_lock:
        response = client.post("/api/observations/thumbnails", json={"ids": [1, 2]})
    assert response.status_code == 200
    assert response.json() == {"thumbnails": {}}  # nothing cached yet: left for the per-pin fallback


def test_trails_limit_is_capped(client: TestClient) -> None:
    query = {"lat": 45.1, "lng": -122.1}
    assert client.get("/api/trails", params={**query, "limit": 500}).status_code == 200
    assert client.get("/api/trails", params={**query, "limit": 501}).status_code == 422


def test_metrics_counts_the_backlog_once_per_ttl(client: TestClient, con: psycopg.Connection) -> None:
    con.execute("INSERT INTO backfill_queue (kind, obs_id, priority) VALUES ('elevation', 1, 5)")
    assert 'foray_backlog_depth{kind="elevation"} 1.0' in client.get("/metrics").text

    con.execute("INSERT INTO backfill_queue (kind, obs_id, priority) VALUES ('elevation', 2, 5)")

    assert 'foray_backlog_depth{kind="elevation"} 1.0' in client.get("/metrics").text


def test_observation_photos_includes_the_corners_of_the_cell(client: TestClient, con: psycopg.Connection) -> None:
    # The spatial prefilter is a circle around the cell; it must reach every vertex (issue #534).
    cell = h3.latlng_to_cell(45.1, -122.1, 4)
    center_lat, center_lng = h3.cell_to_latlng(cell)
    corners = [
        (center_lat + (lat - center_lat) * 0.999, center_lng + (lng - center_lng) * 0.999)
        for lat, lng in h3.cell_to_boundary(cell)
    ]
    con.execute("INSERT INTO taxa (taxon_id, name, rank) VALUES (55555, 'Boletus', 'genus') ON CONFLICT DO NOTHING")
    with con.cursor() as cur:
        cur.executemany(
            "INSERT INTO observations (id, taxon_id, lat, lng, observed_on, month, quality_grade, obscured)"
            " VALUES (%s, 55555, %s, %s, '2026-05-01', 5, 'research', false)",
            [(index, lat, lng) for index, (lat, lng) in enumerate(corners, start=900_001)],
        )

    found, _ = scoring.recent_observations(
        con, region_id=cell, taxon_ids=[55555], h3_resolution=4, months=[5], limit=50
    )

    assert {obs["id"] for obs in found} >= set(range(900_001, 900_001 + len(corners)))


def test_metrics_waits_out_the_ttl_after_a_timed_out_count(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def timed_out(conn: psycopg.Connection, kind: str) -> int:
        calls.append(kind)
        raise psycopg.errors.QueryCanceled("statement timeout")

    monkeypatch.setattr(metrics, "backfill_queue_depth", timed_out)

    first = client.get("/metrics")
    second = client.get("/metrics")

    assert first.status_code == second.status_code == 200
    assert "foray_backlog_depth{" not in second.text
    assert calls == ["elevation"]  # one attempt, not one per scrape
