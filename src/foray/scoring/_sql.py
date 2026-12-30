"""SQL fragments and the genus-name lookup shared across the scoring package.

``regions``, ``ranking`` and ``queries`` all build queries over ``observations`` with the
same research-grade filter, the same decoy-aware center expressions, and the same
``taxon_id`` / ``IN (...)`` fragment helpers. They live here so the three modules can share
them without importing each other.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import NamedTuple

import psycopg

from foray.cache.taxa import Targets, taxon_labels

# The "research-grade only" invariant (see AGENTS.md) is enforced here, centrally, rather
# than trusted from the iNat API query param it started as (inat.py) - any row that lands in
# `observations` some other way (a future bulk loader, a manual insert) still can't leak into
# scoring.
# Explicit column list rather than `o.*`: the binned subquery feeds the big `GROUP BY`s in
# `regions` / `ranking` / `queries`, and `SELECT o.*` drags every observation column (incl.
# `positional_accuracy`, `revalidated_at`) through each one. This is every column the aggregates
# actually read - keep it in sync when a query starts consuming a new one.
# issue #337: `region_id` is now an H3 cell (`h3_lat_lng_to_cell`), not a `"{ilat}_{ilng}"`
# degree-grid key - see geo.py's module docstring for why (the old grid's `cos(lat)` distortion).
# `h3_lat_lng_to_cell` takes a plain Postgres `point` as `(x, y)` = `(lng, lat)` - confirmed
# live against the installed extension (issue #337 scoping comment): despite the function's own
# name suggesting `(lat, lng)`, swapping the order silently produces a valid-looking but wrong
# cell for every non-null-island coordinate, so this is exercised directly by
# ``tests/scoring/test_scoring.py`` rather than trusted from the docs.
#
# `lat`/`lng` range guard (Copilot review, PR #370): the old `floor(coord / cell_deg)` formula
# never raised on a garbage coordinate, it just produced a nonsense-but-valid-looking region_id.
# `h3_lat_lng_to_cell` raises instead (H3CellInvalidError, a ValueError subclass) on an
# out-of-range point, so without this filter one bad research-grade row would take down every
# phenology rebuild, ranking query, and alert scan that reads through BINNED - the exact
# in-range check `observations_missing_elevation`/`_precip` already apply for the same reason
# (`cache._BACKFILL_ELIGIBLE`).
BINNED = """
SELECT
    o.id, o.taxon_id, o.species_id, o.lat, o.lng, o.observed_on, o.month, o.quality_grade,
    o.obscured, o.place_guess, o.uri, o.elevation_m, o.precip_7d_mm, o.precip_30d_mm,
    h3_lat_lng_to_cell(POINT(o.lng, o.lat), {resolution})::text AS region_id
FROM observations o
WHERE o.quality_grade = 'research'
      AND o.lat BETWEEN -90 AND 90 AND o.lng BETWEEN -180 AND 180
"""

# A geoprivacy-obscured observation's cached point is iNat's randomized decoy coordinate, not
# the true find location - averaging it in alongside precise points pulls a region's displayed
# center off target. Excludes obscured rows
# from the average when at least one precise point exists in the group; falls back to including
# them only when every row in the group is obscured, so the average is never NULL.
CENTER_LAT = "COALESCE(AVG(lat) FILTER (WHERE NOT COALESCE(obscured, false)), AVG(lat))::double precision"
CENTER_LNG = "COALESCE(AVG(lng) FILTER (WHERE NOT COALESCE(obscured, false)), AVG(lng))::double precision"

# A WGS84 point as `geography`, for the PostGIS radius reads in `queries.py` (issue #268). The
# two params are (lng, lat) in that order - ST_MakePoint is X, Y - and it pairs with the
# GIST-indexed `geom` column via `ST_DWithin(geom, GEOG_POINT, <metres>)` (index filter) and
# `ORDER BY geom <-> GEOG_POINT` (index-assisted KNN sort). Distance back to km is
# `ST_Distance(geom, GEOG_POINT) / 1000.0` - true point-to-geometry metres on the sphere, the
# same model as `foray.geo.haversine_km`.
GEOG_POINT = "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography"


# Appended to ``BINNED`` by reads that only care about one area. A cell id is computed per row,
# so without this a filter on ``region_id`` reads the whole table (issue #534). Params are
# (lng, lat, metres); the circle only has to cover the area, ``region_id`` stays the exact test.
BINNED_WITHIN = f" AND o.geom IS NOT NULL AND ST_DWithin(o.geom, {GEOG_POINT}, %s)"


# Beyond this, "no trailhead nearby" and "this area isn't mapped yet" are indistinguishable, so
# a nearest-access lookup should return unknown (no score effect) rather than a distance that
# would always trip the remote penalty. Also bounds the KNN so a stale row from a prior home / a
# different refresh area can't be the "nearest" match (Copilot review, PR #307). Shared between
# ``queries.region_access`` (the live, batched nearest-trailhead/campground lookup
# ``ranking._apply_access`` runs on every ranking request) - keep any other consumer on this cutoff.
ACCESS_SEARCH_KM = 45.0


def sql_in(ids: list[int]) -> str:
    """SQL fragment for ``IN (...)``. An empty list becomes the literal ``NULL`` (matches
    nothing, valid SQL) rather than an empty ``IN ()``, which Postgres rejects as a syntax
    error - e.g. when ``months`` is empty.
    """
    return ",".join("%s" for _ in ids) if ids else "NULL"


def target_filter(
    targets: Targets, column: str = "taxon_id", species_column: str = "species_id"
) -> tuple[str, list[list[int]]]:
    """``(sql, params)`` restricting observation rows to the targets (issue #464): genus targets
    match ``column`` (the genus ``taxon_id``), species targets match ``species_column``. Covering
    the whole scope (an empty selection, or a pick of a scope root) is ``TRUE`` - "everything
    nearby", unlike an empty id list, which would match nothing. Targets that expanded to no ids
    (a family with no cached genera) are ``FALSE``. One ``= ANY(%s)`` array param per kind, so a
    large expansion (an order's hundreds of genera) is not inlined into the statement.
    """
    if targets.covers_all:
        return "TRUE", []
    parts: list[str] = []
    params: list[list[int]] = []
    if targets.genus_ids:
        parts.append(f"{column} = ANY(%s)")
        params.append(list(targets.genus_ids))
    if targets.species_ids:
        parts.append(f"{species_column} = ANY(%s)")
        params.append(list(targets.species_ids))
    if not parts:
        return "FALSE", []
    return "(" + " OR ".join(parts) + ")", params


_PHENOLOGY_COLUMNS = "region_id, center_lat, center_lng, taxon_id, month, cnt"


def phenology_source(targets: Targets) -> tuple[str, list[list[int]]]:
    """``(sql, params)`` for a subquery over the materialized phenology of the targets, with the
    columns ``region_id, center_lat, center_lng, taxon_id, month, cnt``: genus targets read
    ``phenology``, species targets ``phenology_species`` (``taxon_id`` is then the species id), and
    both together are unioned. Genus and species ids never collide (both are iNat taxon ids), so the
    caller can group by ``taxon_id`` across the mix."""
    if targets.covers_all:
        return f"SELECT {_PHENOLOGY_COLUMNS} FROM phenology", []
    selects: list[str] = []
    params: list[list[int]] = []
    if targets.genus_ids:
        selects.append(f"SELECT {_PHENOLOGY_COLUMNS} FROM phenology WHERE taxon_id = ANY(%s)")
        params.append(list(targets.genus_ids))
    if targets.species_ids:
        selects.append(f"SELECT {_PHENOLOGY_COLUMNS} FROM phenology_species WHERE taxon_id = ANY(%s)")
        params.append(list(targets.species_ids))
    if not selects:
        return f"SELECT {_PHENOLOGY_COLUMNS} FROM phenology WHERE FALSE", []
    return " UNION ALL ".join(selects), params


class GenusLabel(NamedTuple):
    """How a genus is shown: scientific name, optional common name, and its icon key
    (``foray.genus_icons``)."""

    name: str
    common_name: str | None
    icon: str


def unknown_genus(taxon_id: int) -> GenusLabel:
    """The label for a taxon_id missing from the catalog - its id as the name."""
    return GenusLabel(str(taxon_id), None, "generic")


def genus_name_map(con: psycopg.Connection, taxon_ids: Collection[int]) -> dict[int, GenusLabel]:
    """taxon_id -> ``GenusLabel`` for the given ids (a genus, or - for species targets - a species,
    which wears its genus's icon).

    ``name`` is the primary display label; ``common_name`` is optional enrichment (most taxa lack an
    English one on iNat). Scoped to ``taxon_ids`` since callers only look up the handful of taxa in
    their own result rows.
    """
    return {
        taxon_id: GenusLabel(label["name"], label["common_name"], label["icon"])
        for taxon_id, label in taxon_labels(con, taxon_ids).items()
    }
