"""The read repository: point-and-radius lookups over the cached layers.

``camps_near`` / ``land_near`` / ``trails_near`` / ``nearest_trail`` / ``get_trail`` read the
ingested camp / public-land / trail caches; ``place_calendar`` / ``recent_observations`` /
``alerts`` / ``precise_observations`` read ``phenology`` / ``observations``. All of them return
an empty result when nothing is ingested yet, matching each other.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Literal, LiteralString, cast

import h3
import psycopg

from foray.cache import Targets, region_precip
from foray.cache.taxa import as_targets
from foray.geo import bbox_around, cell_radius_km, grid_cell, grid_cell_center, haversine_km
from foray.scoring._sql import (
    ACCESS_SEARCH_KM,
    BINNED,
    BINNED_WITHIN,
    CENTER_LAT,
    CENTER_LNG,
    GEOG_POINT,
    genus_name_map,
    phenology_source,
    sql_in,
    target_filter,
    unknown_genus,
)
from foray.scoring.models import CAMP_TYPES, CampSite, FireNear, LandParcel, StopPin, Trail

_CALENDAR_SPECIES_PER_MONTH = 15


def camps_near(
    con: psycopg.Connection,
    *,
    lat: float,
    lng: float,
    radius_km: float,
    free_only: bool = False,
    limit: int | None = None,
) -> list[CampSite]:
    """Campsites within ``radius_km`` of a point, ranked free-first then by distance.

    ``free`` is only TRUE where the source explicitly said so; ``free_only`` therefore
    keeps just those (it never guesses that an unpriced site is free). The radius cut is an
    index-backed ``ST_DWithin`` on the ``geom`` column (issue #268); ``ST_Distance`` returns
    the exact sphere distance in the same query. No rows ingested yet yields an empty list,
    mirroring the other modes. ``limit`` caps the ranked result after sorting, mirroring
    ``trails_near``.
    """
    # Only constant fragments (GEOG_POINT) are interpolated; the annotation keeps that explicit
    # and preserves the module's SQL-injection discipline. Same pattern in the other near-* reads.
    sql: LiteralString = f"""
        WITH pt AS (SELECT {GEOG_POINT} AS g)
        SELECT id,
               CASE WHEN c.camp_type = 'pitch' AND coalesce(c.pitch_count, 0) > 1 THEN 'Campsite (OSM)'
                    ELSE c.name END,
               kind, fee, free, lat, lng, source, url, reservable, fee_low, fee_high,
               c.camp_type, coalesce(c.pitch_count, 0),
               ST_Distance(c.geom, pt.g) / 1000.0 AS dist_km
        FROM campsites c, pt
        WHERE c.geom IS NOT NULL AND ST_DWithin(c.geom, pt.g, %s)
        """
    rows = con.execute(sql, [lng, lat, radius_km * 1000.0]).fetchall()

    # Keep the unrounded distance alongside each site so ranking is exact; distance_km is
    # only rounded for display and must not be the sort key (near-equal sites would tie).
    scored: list[tuple[bool, float, CampSite]] = []
    for (
        site_id,
        name,
        kind,
        fee,
        free,
        site_lat,
        site_lng,
        source,
        url,
        reservable,
        fee_low,
        fee_high,
        camp_type,
        pitch_count,
        dist,
    ) in rows:
        if free_only and not free:
            continue
        site = CampSite(
            id=site_id,
            name=name,
            kind=kind,
            fee=fee,
            free=free,
            center_lat=site_lat,
            center_lng=site_lng,
            distance_km=round(dist, 1),
            source=source,
            url=url,
            reservable=reservable,
            fee_low=fee_low,
            fee_high=fee_high,
            camp_type=camp_type if camp_type in CAMP_TYPES else None,
            pitch_count=pitch_count,
        )
        scored.append((free is not True, dist, site))
    # Free sites first (True > None/False), then nearest by true distance.
    scored.sort(key=lambda item: (item[0], item[1]))
    sites = [site for _, _, site in scored]
    return sites[:limit] if limit is not None else sites


def fire_near(
    con: psycopg.Connection,
    *,
    lat: float,
    lng: float,
    radius_km: float,
    status: str | None = None,
    limit: int | None = None,
) -> list[FireNear]:
    """Active fires and recent burn scars within ``radius_km`` of ``(lat, lng)`` (issue #227) -
    the card / plan-stop warning annotation (the map layer is vector tiles, issue #336 PR 2).

    Index-backed ``ST_DWithin`` on ``geom``; ``ST_Distance`` gives the exact point-to-perimeter
    distance in the same query (issue #268 - previously a bbox prefilter then a ``haversine_km``
    cut on the representative center). ``status`` filters to ``'active'`` or ``'historical'``
    (both by default). Empty when nothing is ingested yet."""
    try:
        where_status: LiteralString = " AND status = %s" if status else ""
        params: list[Any] = [lng, lat, radius_km * 1000.0]
        if status:
            params.append(status)
        rows = con.execute(
            cast(
                LiteralString,
                f"""
                WITH pt AS (SELECT {GEOG_POINT} AS g)
                SELECT f.id, f.name, f.status, f.fire_year, f.percent_contained, f.gis_acres,
                       f.dominant_severity, f.is_point, f.incident_url, f.center_lat, f.center_lng,
                       ST_Distance(f.geom, pt.g) / 1000.0 AS dist_km
                FROM fire_perimeters f, pt
                WHERE f.geom IS NOT NULL AND ST_DWithin(f.geom, pt.g, %s)
                """
                + where_status,
            ),
            params,
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        con.rollback()
        return []
    scored: list[tuple[float, FireNear]] = []
    for (
        fire_id,
        name,
        fire_status,
        fire_year,
        percent_contained,
        gis_acres,
        dominant_severity,
        is_point,
        incident_url,
        center_lat,
        center_lng,
        dist,
    ) in rows:
        scored.append(
            (
                dist,
                FireNear(
                    id=fire_id,
                    name=name,
                    status=fire_status,
                    fire_year=fire_year,
                    center_lat=center_lat,
                    center_lng=center_lng,
                    distance_km=round(dist, 1),
                    percent_contained=percent_contained,
                    gis_acres=gis_acres,
                    dominant_severity=dominant_severity,
                    is_point=is_point or False,
                    incident_url=incident_url,
                ),
            )
        )
    scored.sort(key=lambda item: item[0])
    fires = [fire for _, fire in scored]
    return fires[:limit] if limit is not None else fires


TrailSort = Literal["nearest", "relevance", "longest"]

# A trailhead / path is worth listing (vs. leaving as a thin line on the map) if it is named, is
# part of a hiking route, or runs at least this far - keeps the list clear of OSM's 50-200 m
# connector stubs (issue #306). Synthetic names all end in "(OSM)".
_SIGNIFICANT_LENGTH_KM = 0.5
_ROUTE_RELEVANCE_BONUS = 3.0  # a trailhead whose trail is a named route sorts well above a spur
# Target-genus observations within this of the trail line push it up the relevance sort - a
# trail that runs through where the mushrooms are is the point (issue #306). Log-scaled so a
# handful of finds matters but a hotspot doesn't swamp length/route entirely.
_OBS_RELEVANCE_RADIUS_M = 500
_OBS_RELEVANCE_WEIGHT = 2.5
# For ``kind='road'`` obs-density *is* the ranking: an old forest road is worth walking because
# the mushrooms fruit along it, not because it is long or named. So roads get a much heavier obs
# weight and their length is log-damped (a 20 km road with no finds shouldn't outrank a 2 km one
# that runs through a hotspot).
_ROAD_OBS_RELEVANCE_WEIGHT = 6.0
_ROAD_LENGTH_WEIGHT = 1.0
# A forest road closed to motor vehicles but open on foot is prime foraging - walk-in, less
# picked - so being gated is a positive signal here, not the access penalty it looks like.
_WALK_IN_RELEVANCE_BONUS = 2.0

# Values of ``motor_vehicle`` / ``access`` that keep the general public from *driving* in.
_CLOSED_TO_PUBLIC = frozenset({"no", "private", "permit", "forestry", "agricultural", "delivery", "military"})
# ``foot`` values that positively grant walking access (needed to override a blanket ``access=*``,
# which by OSM convention closes every mode including foot).
_FOOT_ALLOWED = frozenset({"yes", "permissive", "designated", "official", "customers", "permit"})
_FOOT_DENIED = frozenset({"no", "private"})
# Physical barriers on the way that stop a vehicle but not a walker. A ``barrier=gate`` node
# sitting on a forest road (detected at ingest, ``sources.trails._parse_trails``) stands in for
# an absent ``motor_vehicle``/``access`` tag - but an explicit ``access=private`` still wins.
_GATE_BARRIERS = frozenset({"gate", "lift_gate", "swing_gate", "bollard", "block", "chain"})


def _walk_in(attrs: dict[str, str] | None) -> bool:
    """True for a forest road the public can't *drive* but can still walk.

    ``motor_vehicle`` restricts only vehicles, so a ``motor_vehicle=no`` road is walk-in unless
    ``foot`` explicitly denies it. A blanket ``access=*`` closes every mode by OSM convention, so
    that only counts as walk-in when ``foot`` is explicitly re-granted - a gate/bollard node on
    the way (``barrier``) does not override that legal closure. Absent an ``access=*`` closure, a
    gate is walk-in on its own (it stands in for a missing ``motor_vehicle=no``).
    """
    if not attrs:
        return False
    foot = attrs.get("foot")
    if foot in _FOOT_DENIED:
        return False
    if attrs.get("access") in _CLOSED_TO_PUBLIC:
        return foot in _FOOT_ALLOWED
    if attrs.get("barrier") in _GATE_BARRIERS:
        return True
    return attrs.get("motor_vehicle") in _CLOSED_TO_PUBLIC


def trails_near(
    con: psycopg.Connection,
    *,
    lat: float,
    lng: float,
    radius_km: float,
    kind: str | None = None,
    limit: int | None = None,
    sort: TrailSort = "nearest",
    significant_only: bool = False,
    taxon_ids: Sequence[int] | Targets | None = None,
    with_camp_distance: bool = True,
    with_geometry: bool = True,
    distinct_names: bool = True,
) -> list[Trail]:
    """Trails within ``radius_km`` of a hotspot.

    ``sort`` orders the result: ``"nearest"`` (default, unchanged) by point-to-trail distance;
    ``"relevance"`` by a trail-prominence score (part of a named route, then the length of the
    trail the row leads to, then target-genus observations hugging the line) with distance as the
    tiebreak; ``"longest"`` by that length. For ``kind='road'`` rows the relevance score is
    re-weighted (see ``_ROAD_OBS_RELEVANCE_WEIGHT``): obs-density dominates, length is log-damped,
    and a gated-but-walkable road (``_walk_in``) gets a bonus.
    ``relevance`` / ``longest`` can't use the KNN pre-limit, so they fetch every trail in the
    radius (hard-capped) then sort. ``significant_only`` drops rows that are an unnamed
    sub-0.5 km stub with no route - the OSM connector noise the Details list shouldn't show.

    Index-backed ``ST_DWithin`` on ``geom`` for the radius cut; ``ST_Distance`` gives the exact
    point-to-trail distance (issue #268 - previously a bbox prefilter then a ``haversine_km``
    cut on each trail's stored center). Each trail is annotated with the distance to the nearest
    cached campsite (``camp_distance_km``) so the UI can show the "park -> hike -> fungi" chain -
    a ``LATERAL`` KNN join off ``ix_campsites_geom`` (issue #268 PR 5 - previously an
    O(trails-in-radius * all-campsites) Python loop, ~13s on a 1M-trail / 17k-camp prod cache).

    ``kind`` restricts to one element class, or several comma-separated (the destination-card
    trail list asks for ``"trailhead,path,route"`` - issue #306 C1, a park's named paths matter
    where trailhead nodes are sparse). ``limit`` caps the result - and when set, is pushed into the
    query as ``ORDER BY <-> LIMIT`` so only that many trails are fetched (and camp-joined),
    rather than every trail in the radius then trimmed. ``with_camp_distance=False`` drops the
    per-trail nearest-camp LATERAL entirely - the trip planner only wants the single nearest
    trail's geometry and does its own ``camps_near``, and that join still costs seconds per
    call in trail-dense terrain. No rows ingested yet yields an empty list.

    ``with_geometry=False`` drops each trail's GeoJSON from the result (``geometry`` is ``None``).
    The ``/api/trails`` list only shows names + distances and fetches real geometry per row via
    ``/api/trails/network``, so shipping every LineString there is megabytes of unused payload.

    Ownership (``land_agency`` / ``land_unit``) is read straight off ``trails`` - persisted at
    ingest time by ``cache._assign_trail_land`` (issue #335 PR 2) rather than joined live here,
    so it costs nothing extra on the up-to-500-row relevance/longest candidate scan either.
    """
    # params are appended in the order their %s appears in the final SQL: GEOG_POINT (CTE) ->
    # obs_join (FROM) -> radius (WHERE) -> kind (WHERE) -> limit (ORDER BY).
    params: list[Any] = [lng, lat]
    # `geojson` lives in `trail_geometry`, not `trails` (issue #333 PR 2, migration 45) - only
    # joined when a caller actually wants it, so the common `with_geometry=False` list-view path
    # (and the up-to-500-row relevance/longest candidate scan before it's trimmed) never touches
    # that table at all, not even to discard the column.
    if with_geometry:
        geojson_select: LiteralString = "g.geojson"
        geom_join: LiteralString = " LEFT JOIN trail_geometry g ON g.id = t.id"
    else:
        geojson_select = "NULL::text"
        geom_join = ""
    # ``kind`` may name one element class or several, comma-separated (the destination-card
    # trail list asks for ``"trailhead,path,route"`` so a park's marquee named paths show
    # alongside the sparse trailhead nodes - issue #306 C1).
    kinds = [part.strip() for part in kind.split(",") if part.strip()] if kind else None
    kind_filter: LiteralString = "AND t.kind = ANY(%s)" if kinds else ""
    # A trailhead row's "prominence" comes from the trail it leads to (its ``connects`` list); a
    # path/route row's from itself. ``lead`` carries the best connected trail's length + whether
    # any is a route so ``relevance`` / ``longest`` can rank on it - only joined when sorting on it.
    if sort == "nearest":
        lead_join: LiteralString = ""
        lead_select: LiteralString = "NULL::double precision AS lead_len, NULL::boolean AS has_route"
    else:
        lead_join = """
        LEFT JOIN LATERAL (
            SELECT sum(ct.length_km) AS lead_len, bool_or(ct.kind = 'route') AS has_route
            FROM trails ct
            WHERE COALESCE(t.route_ids, t.connects) IS NOT NULL
              AND ct.id = ANY(COALESCE(t.route_ids, t.connects))
        ) lead ON true"""
        lead_select = "lead.lead_len, lead.has_route"
    # Foraging-relevance term: count target-genus observations hugging the trail line. Only for a
    # relevance sort with a genus filter - "all genera" would just count every fungus everywhere.
    # `(o.taxon_id + 0)` keeps the planner off the taxon btree: left indexable, it BitmapAnds the
    # handful of obs near each trail with *every* obs of the genus (18k for Cantharellus), once
    # per candidate trail - ~1.7 ms x up to 500 trails, which pushed /api/trails past the
    # request statement_timeout on prod. The geom index alone is selective enough here.
    relevance_targets = as_targets(con, taxon_ids) if taxon_ids else None
    if sort == "relevance" and relevance_targets is not None and not relevance_targets.covers_all:
        target_sql, target_params = target_filter(relevance_targets, "(o.taxon_id + 0)", "(o.species_id + 0)")
        # A trailhead is measured along the route it leads along (``route_ids``, else the ways its
        # node touches), not the 500 m around its node; a line row along its own geometry.
        obs_join: LiteralString = cast(
            LiteralString,
            f"""
        LEFT JOIN LATERAL (
            SELECT ST_Collect(rt.geom::geometry)::geography AS g
            FROM trails rt
            WHERE t.kind = 'trailhead' AND rt.id = ANY(COALESCE(t.route_ids, t.connects))
        ) route ON true
        LEFT JOIN LATERAL (
            SELECT count(*) AS n FROM observations o
            WHERE o.geom IS NOT NULL
              AND ST_DWithin(o.geom, COALESCE(route.g, t.geom), {_OBS_RELEVANCE_RADIUS_M})
              AND o.quality_grade = 'research' AND {target_sql}
        ) obs ON true""",
        )
        obs_select: LiteralString = "obs.n"
        params.extend(target_params)
    else:
        obs_join = ""
        obs_select = "0::bigint"

    params.append(radius_km * 1000.0)
    if kinds:
        params.append(kinds)

    order_limit: LiteralString = ""
    if sort == "nearest" and limit is not None:
        # geography `<->` is true spherical distance in PostGIS >= 2.2 (same as ST_Distance,
        # not a centroid approximation), so the KNN pre-limit picks the genuine nearest N -
        # the Python re-sort below just orders them. Same pattern as `nearest_trail`.
        order_limit = "ORDER BY t.geom <-> pt.g LIMIT %s"
        params.append(limit)
    elif sort != "nearest":
        # relevance / longest need every candidate before sorting; cap so a trail-dense radius
        # can't return a pathological row count.
        order_limit = "ORDER BY t.geom <-> pt.g LIMIT 500"
    sql: LiteralString = f"""
        WITH pt AS (SELECT {GEOG_POINT} AS g)
        SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, {geojson_select} AS geojson,
               t.length_km, t.attrs,
               ST_Distance(t.geom, pt.g) / 1000.0 AS dist_km,
               NULL::double precision AS camp_km,
               {lead_select},
               {obs_select} AS obs_n,
               t.forage_obs,
               t.land_agency, t.land_unit
        FROM trails t{geom_join}, pt{lead_join}{obs_join}
        WHERE t.geom IS NOT NULL AND ST_DWithin(t.geom, pt.g, %s) {kind_filter}
        {order_limit}
        """
    rows = con.execute(sql, params).fetchall()

    # row layout: [8] this row's own length_km, [9] attrs, [10] unrounded distance, [11] camp
    # distance, [12] best connected length, [13] connects-a-route flag, [14] target-genus obs
    # count near the line (query-time, genus-filtered), [15] persisted genus-agnostic forage_obs,
    # [16]/[17] persisted land_agency/land_unit. Prominence is the lead trail's length (for a
    # trailhead) or the row's own (for a path), plus a route bonus, plus a log-scaled
    # foraging-density term.
    def lead_length(row: Sequence[Any]) -> float:
        """A trail row's own length, or the length of the trail it leads to if it is a trailhead."""
        return row[12] if row[12] is not None else (row[8] or 0.0)

    def significant(row: Sequence[Any]) -> bool:
        """Whether a row earns a place in a significant-only list: named, a route, or long enough (unnamed trailheads
        never do)."""
        name, row_kind = row[1], row[2]
        named = name is not None and not name.endswith("(OSM)")
        if row_kind == "trailhead":
            # "Trailhead (OSM) - 16 mi" tells the user nothing whatever it connects to, so an
            # unnamed trailhead never makes the list (it's still drawn on the map).
            return named
        # A path / route / road earns its row by being named, being a route, or running far
        # enough - a ref-only forest road (ingest sets its name to the ref, e.g. "FR 300") is
        # already "named" here; a genuinely unnamed one still counts on length, same as any path.
        return named or row_kind == "route" or lead_length(row) >= _SIGNIFICANT_LENGTH_KM

    def relevance(row: Sequence[Any]) -> float:
        """The ``sort=relevance`` score; roads weigh nearby records heavily and get a walk-in bonus."""
        row_kind = row[2]
        route_bonus = _ROUTE_RELEVANCE_BONUS if (row[13] or row_kind == "route") else 0.0
        if row_kind == "road":
            attrs = json.loads(row[9]) if row[9] else None
            obs_bonus = _ROAD_OBS_RELEVANCE_WEIGHT * math.log1p(row[14] or 0)
            length_term = _ROAD_LENGTH_WEIGHT * math.log1p(lead_length(row))
            walk_in_bonus = _WALK_IN_RELEVANCE_BONUS if _walk_in(attrs) else 0.0
            return length_term + route_bonus + obs_bonus + walk_in_bonus
        obs_bonus = _OBS_RELEVANCE_WEIGHT * math.log1p(row[14] or 0)
        return lead_length(row) + route_bonus + obs_bonus

    candidates = [row for row in rows if not significant_only or significant(row)]
    if sort == "relevance":
        candidates.sort(key=lambda row: (-relevance(row), row[10]))
    elif sort == "longest":
        candidates.sort(key=lambda row: (-lead_length(row), row[10]))
    else:
        # Rank on the unrounded distance so near-ties keep their true order (matches ``camps_near``).
        candidates.sort(key=lambda row: row[10])
    if distinct_names and (significant_only or kinds == ["trailhead"]):
        # `distinct_names=False` (the map's circle layer, issue #451) keeps every row: repeated
        # names there are different places, not duplicates the 50 m trailhead dedup missed.
        # Several rows often share a name: different access points to one park, or the OSM way
        # segments of one long named trail. For the card list (``significant_only``) keep only
        # the best-ranked of each name so it isn't three "Beaver Pond Natural Area" rows or a
        # dozen "James Irvine Trail" segments. Unnamed rows (name None) are never collapsed.
        seen: set[str] = set()
        deduped = []
        for row in candidates:
            if row[1]:
                if row[1] in seen:
                    continue
                seen.add(row[1])
            deduped.append(row)
        candidates = deduped
    trails = [
        _base_trail(
            row,
            distance_km=row[10],
            camp_distance_km=None,
            forage_obs=row[15],
            land_agency=row[16],
            land_unit=row[17],
        )
        for row in candidates
    ]
    result = trails[:limit] if limit is not None else trails
    if with_camp_distance:
        result = _with_camp_distance(con, result)
    # The live count is for a card-sized list; the map's circle layer asks for hundreds of rows
    # it only draws as pins, and counting those is what the statement timeout was written for.
    return with_live_forage(con, result) if limit is not None and limit <= _LIVE_FORAGE_MAX_ROWS else result


_CAMP_DISTANCE_SQL: LiteralString = """
    SELECT t.id, camp.d / 1000.0
    FROM trails t
    LEFT JOIN LATERAL (
        SELECT ST_Distance(c.geom, t.geom) AS d
        FROM campsites c
        WHERE c.geom IS NOT NULL
        ORDER BY c.geom <-> t.geom
        LIMIT 1
    ) camp ON true
    WHERE t.id = ANY(%s)
"""


def _with_camp_distance(con: psycopg.Connection, trails: list[Trail]) -> list[Trail]:
    """``trails`` with the distance to each one's nearest cached campsite. Looked up only for the
    rows being returned: nothing sorts or filters on it, and a relevance sort reads ~500."""
    if not trails:
        return trails
    found = dict(con.execute(_CAMP_DISTANCE_SQL, [[trail.id for trail in trails]]).fetchall())
    return [
        replace(trail, camp_distance_km=None if (km := found.get(trail.id)) is None else round(km, 1))
        for trail in trails
    ]


_LIVE_FORAGE_MAX_ROWS = 50  # rows per call that get a live count; larger lists wait for the backfill

_LIVE_FORAGE_SQL: LiteralString = f"""
    SELECT t.id, (
        SELECT count(*) FROM observations o
        WHERE o.geom IS NOT NULL AND o.quality_grade = 'research'
          AND NOT COALESCE(o.obscured, false)
          AND o.taxon_id IN (SELECT taxon_id FROM taxa WHERE rank = 'genus')
          AND ST_DWithin(o.geom, COALESCE(route.g, t.geom), {_OBS_RELEVANCE_RADIUS_M})
    )
    FROM trails t
    LEFT JOIN LATERAL (
        SELECT ST_Collect(rt.geom::geometry)::geography AS g
        FROM trails rt
        WHERE t.kind = 'trailhead' AND rt.id = ANY(COALESCE(t.route_ids, t.connects))
    ) route ON true
    WHERE t.id = ANY(%s) AND t.geom IS NOT NULL
"""


def with_live_forage(con: psycopg.Connection, trails: list[Trail]) -> list[Trail]:
    """``trails`` with ``forage_obs`` counted now for rows the nightly backfill has not reached.

    The persisted count rotates through ~1M rows over weeks, so a freshly ingested (or just
    re-linked) trail would show no foraging hint at all. A row that is listed or selected gets its
    count here instead - same rule as the backfill (research-grade, non-obscured, a catalogued
    genus, within the relevance radius of the line, or of a trailhead's whole route) - for at
    most ``_LIVE_FORAGE_MAX_ROWS`` rows per call. Read-only: nothing is persisted.
    """
    missing = [trail.id for trail in trails if trail.forage_obs is None][:_LIVE_FORAGE_MAX_ROWS]
    if not missing:
        return trails
    counts = dict(con.execute(_LIVE_FORAGE_SQL, [missing]).fetchall())
    return [
        replace(trail, forage_obs=counts[trail.id]) if trail.forage_obs is None and trail.id in counts else trail
        for trail in trails
    ]


def _base_trail(
    row: Sequence[Any],
    *,
    distance_km: float,
    camp_distance_km: float | None,
    forage_obs: int | None = None,
    land_agency: str | None = None,
    land_unit: str | None = None,
) -> Trail:
    """Build a ``Trail`` from the standard 10-column prefix
    ``(id, name, kind, source, url, center_lat, center_lng, geojson, length_km, attrs)``."""
    tid, name, kind, source, url, clat, clng, geojson, length_km, attrs = row[:10]
    parsed_attrs = json.loads(attrs) if attrs else None
    return Trail(
        id=tid,
        name=name,
        kind=kind,
        source=source,
        url=url,
        center_lat=clat,
        center_lng=clng,
        distance_km=round(distance_km, 1),
        camp_distance_km=round(camp_distance_km, 1) if camp_distance_km is not None else None,
        geometry=json.loads(geojson) if geojson else None,
        length_km=length_km,
        attrs=parsed_attrs,
        walk_in=kind == "road" and _walk_in(parsed_attrs),
        forage_obs=forage_obs,
        land_agency=land_agency,
        land_unit=land_unit,
    )


def get_trail(con: psycopg.Connection, trail_id: str) -> Trail | None:
    """Single trail row by id, or None if not cached. No camp-distance annotation (see ``trails_near``).

    ``land_agency``/``land_unit`` are read straight off ``trails`` (see ``trails_near`` - both
    persisted at ingest by ``cache._assign_trail_land``, issue #335 PR 2), so this and the list
    view label consistently by construction rather than by running the same join twice.
    """
    row = con.execute(
        """
        SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, g.geojson,
               t.connects, t.length_km, t.attrs, t.land_agency, t.land_unit, t.forage_obs
        FROM trails t
        LEFT JOIN trail_geometry g ON g.id = t.id
        WHERE t.id = %s
        """,
        [trail_id],
    ).fetchone()
    if row is None:
        return None
    (
        trail_id_,
        name,
        kind,
        source,
        url,
        clat,
        clng,
        geojson,
        connects,
        length_km,
        attrs,
        land_agency,
        land_unit,
        forage_obs,
    ) = row
    parsed_attrs = json.loads(attrs) if attrs else None
    return Trail(
        id=trail_id_,
        name=name,
        kind=kind,
        source=source,
        url=url,
        center_lat=clat,
        center_lng=clng,
        distance_km=0.0,
        camp_distance_km=None,
        geometry=json.loads(geojson),
        connects=connects,
        length_km=length_km,
        attrs=parsed_attrs,
        walk_in=kind == "road" and _walk_in(parsed_attrs),
        land_agency=land_agency,
        land_unit=land_unit,
        forage_obs=forage_obs,
    )


# Public-land managers whose parcels can be pinned as a trip stop (issue #311): the federal
# land-management agencies and every state land manager PAD-US distinguishes - the agency values
# `sources.land` writes (BLM / USFS direct, PAD-US codes via `_PADUS_AGENCY_NAMES`). Not offered:
# tribal and military land, local government (city / county / regional / water district),
# private / NGO / joint / unknown, and federal agencies whose holdings aren't public recreation
# land (DOE, NOAA, TVA, BPA, BOEM, NRCS, ARS, BIA). Those stay on the ownership map only. Listing
# a parcel still asserts nothing about access or camping legality (AGENTS.md "No claims").
PINNABLE_LAND_AGENCIES: tuple[str, ...] = (
    # Federal
    "BLM",
    "Bureau of Land Management",
    "USFS",
    "Forest Service",
    "National Park Service",
    "U.S. Fish and Wildlife Service",
    "Bureau of Reclamation",
    "Army Corps of Engineers",
    "Other or Unknown Federal Land",
    # State
    "State Park and Recreation",
    "State Department of Conservation",
    "State Land Board",
    "State Fish and Wildlife",
    "State Department of Natural Resources",
    "State Department of Land",
    "Other or Unknown State Land",
)

# How far from the reference point to look for a parcel's entrance feature, and how many of the
# nearest candidates of each pool to test against the parcel. A wider search on trail-dense
# ground sorts thousands of paths (40 km around Tacoma: ~7,800) - 20 km keeps the entrance
# within the destination's own neighbourhood and the query well inside the 5 s statement cap.
_ENTRANCE_SEARCH_KM = 20.0
_ENTRANCE_CANDIDATES = 100
# Vertex cap per piece when subdividing the clipped parcel - a BLM multipolygon can run to 50k+
# vertices, and intersecting each candidate with the whole thing is what blew the timeout.
_ENTRANCE_PIECE_VERTICES = 128


def land_near(
    con: psycopg.Connection, *, lat: float, lng: float, radius_km: float, limit: int = 20
) -> list[LandParcel]:
    """Pinnable public-land parcels within ``radius_km`` of a point, nearest first (0 km = the
    point is inside). Index-backed KNN on ``public_land.geom``, like the other near-* reads."""
    sql: LiteralString = f"""
        WITH pt AS (SELECT {GEOG_POINT} AS g)
        SELECT p.id, p.agency, p.unit, p.url, ST_Distance(p.geom, pt.g) / 1000.0 AS dist_km
        FROM public_land p, pt
        WHERE p.geom IS NOT NULL AND ST_DWithin(p.geom, pt.g, %s) AND p.agency = ANY(%s)
        ORDER BY p.geom <-> pt.g
        LIMIT %s
        """
    rows = con.execute(sql, [lng, lat, radius_km * 1000.0, list(PINNABLE_LAND_AGENCIES), limit]).fetchall()
    return [
        LandParcel(id=parcel_id, agency=agency, unit=unit, url=url, distance_km=round(dist_km, 2))
        for parcel_id, agency, unit, url, dist_km in rows
    ]


def _land_entrance(con: psycopg.Connection, parcel_id: str, *, lat: float, lng: float) -> StopPin | None:
    """``_land_entrance_lookup`` with JIT off for its statements only.

    PostGIS functions carry very high planner cost estimates, so these small queries cross
    ``jit_above_cost`` and spent 300-800 ms in LLVM compilation for ~60 ms of real work (measured
    on a 53k-vertex BLM parcel and a 244-vertex forest alike). Connections are autocommit, so
    the lookup gets its own transaction (a savepoint when the caller already opened one) and
    ``SET LOCAL`` ends with it - the rest of the request keeps the server default.
    """
    with con.transaction():
        con.execute("SET LOCAL jit = off")
        return _land_entrance_lookup(con, parcel_id, lat=lat, lng=lng)


def _land_entrance_lookup(con: psycopg.Connection, parcel_id: str, *, lat: float, lng: float) -> StopPin | None:
    """A parcel's entrance as seen from ``(lat, lng)``: the nearest point *inside* the parcel on a
    cached forest road or at a trailhead, else on a trail, else the parcel's nearest boundary
    point. Approached from outside, the nearest in-parcel point of a road is where it crosses
    into the parcel - the practical "entrance"; from inside, it's the nearest road point.

    Two queries. First the parcel's nearest point to ``(lat, lng)`` (the reference point itself
    when it's already inside) and its nearest *boundary* point (the "edge" fallback - from
    inside, the interior point would be an arbitrary spot, not a way in). The nearest point is
    the anchor for step two, so a parcel listed from a widened Details search still has its
    entrance looked for where you'd actually approach it, not 50 km back at the destination. Then the entrance search,
    bounded for huge parcels: candidate features within ``_ENTRANCE_SEARCH_KM`` of the anchor
    (nearest ``_ENTRANCE_CANDIDATES`` per pool), and the polygon clipped to that box and
    subdivided into small pieces (bbox-prefiltered with ``&&``) before any intersection - a
    50k-vertex BLM multipolygon intersected whole per candidate hit the 5 s statement cap.
    """
    edge = con.execute(
        """
        SELECT id, agency, unit, ST_Y(near_point), ST_X(near_point), ST_Y(edge_point), ST_X(edge_point)
        FROM (
            SELECT id, agency, unit,
                   -- The search anchor: the reference point itself when it's inside the parcel.
                   ST_ClosestPoint(geom::geometry, ref.g) AS near_point,
                   -- The "edge" fallback: always an actual boundary point, never the interior.
                   ST_ClosestPoint(ST_Boundary(geom::geometry), ref.g) AS edge_point
            FROM public_land, (SELECT ST_SetSRID(ST_MakePoint(%s, %s), 4326) AS g) ref
            WHERE id = %s AND geom IS NOT NULL AND agency = ANY(%s)
        ) parcel
        """,
        [lng, lat, parcel_id, list(PINNABLE_LAND_AGENCIES)],
    ).fetchone()
    if edge is None:
        return None
    pin_id, agency, unit, anchor_lat, anchor_lng, edge_lat, edge_lng = edge
    # Candidate features near the anchor: the nearest of each pool, as plain index-ordered reads,
    # handed to the clip/intersect statement below as EWKB parameters.
    candidates = con.execute(
        """
        (SELECT kind, ST_AsEWKB(geom::geometry) FROM trails
         WHERE kind IN ('road', 'trailhead') AND geom IS NOT NULL
           AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography, %(search_m)s)
         ORDER BY geom <-> ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography
         LIMIT %(cand)s)
        UNION ALL
        (SELECT kind, ST_AsEWKB(geom::geometry) FROM trails
         WHERE kind = 'path' AND geom IS NOT NULL
           AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography, %(search_m)s)
         ORDER BY geom <-> ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography
         LIMIT %(cand)s)
        """,
        {"lat": anchor_lat, "lng": anchor_lng, "search_m": _ENTRANCE_SEARCH_KM * 1000.0, "cand": _ENTRANCE_CANDIDATES},
    ).fetchall()
    best = None
    if candidates:
        box = bbox_around(anchor_lat, anchor_lng, _ENTRANCE_SEARCH_KM)
        best = con.execute(
            """
            WITH piece AS MATERIALIZED (
                SELECT ST_Subdivide(
                    ST_ClipByBox2D(geom::geometry, ST_MakeEnvelope(%(west)s, %(south)s, %(east)s, %(north)s, 4326)),
                    %(piece_vertices)s
                ) AS g
                FROM public_land WHERE id = %(parcel)s
            ),
            cand AS MATERIALIZED (
                SELECT kind, ST_GeomFromEWKB(wkb) AS g FROM unnest(%(kinds)s::text[], %(wkbs)s::bytea[]) AS c(kind, wkb)
            ),
            entrance AS (
                SELECT cand.kind,
                       ST_ClosestPoint(
                           ST_Intersection(cand.g, piece.g), ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)
                       ) AS g
                FROM cand JOIN piece ON cand.g && piece.g AND ST_Intersects(cand.g, piece.g)
            )
            SELECT kind, ST_Y(g), ST_X(g) FROM entrance
            WHERE NOT ST_IsEmpty(g)
            ORDER BY (kind = 'path'), g <-> ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)
            LIMIT 1
            """,
            {
                "parcel": parcel_id,
                "lat": lat,
                "lng": lng,
                "kinds": [kind for kind, _wkb in candidates],
                "wkbs": [wkb for _kind, wkb in candidates],
                "west": box.min_lng,
                "south": box.min_lat,
                "east": box.max_lng,
                "north": box.max_lat,
                "piece_vertices": _ENTRANCE_PIECE_VERTICES,
            },
        ).fetchone()
    entrance_kind, entrance_lat, entrance_lng = best if best else ("edge", edge_lat, edge_lng)
    return StopPin(
        kind="land",
        id=pin_id,
        name=unit or agency or "Public land",
        feature_kind=entrance_kind,
        lat=entrance_lat,
        lng=entrance_lng,
    )


PinKind = Literal["camp", "trail", "land"]


def resolve_pin(
    con: psycopg.Connection, kind: PinKind, feature_id: str, *, near: tuple[float, float] | None = None
) -> StopPin | None:
    """A cached campsite, trail or public-land parcel as a trip-stop pin (issue #311), or None
    when it's no longer cached (re-ingest dropped it) - the planner then falls back to the
    region centroid.

    A trail's point is its stored representative ``center_lat``/``center_lng``: the node itself
    for a trailhead, the line's representative point for a path / route / forest road. A land
    parcel has no single point, so its pin is the entrance seen from ``near`` (the stop's
    region centre) - see ``_land_entrance``; ``near`` is required for ``kind='land'``.
    """
    if kind == "land":
        if near is None:
            raise ValueError("resolve_pin(kind='land') needs a `near` reference point")
        return _land_entrance(con, feature_id, lat=near[0], lng=near[1])
    sql: LiteralString = (
        "SELECT id, name, kind, lat, lng FROM campsites WHERE id = %s"
        if kind == "camp"
        else "SELECT id, name, kind, center_lat, center_lng FROM trails WHERE id = %s"
    )
    row = con.execute(sql, [feature_id]).fetchone()
    if row is None:
        return None
    pin_id, name, feature_kind, lat, lng = row
    return StopPin(kind=kind, id=pin_id, name=name, feature_kind=feature_kind, lat=lat, lng=lng)


def connected_trails(con: psycopg.Connection, trail_ids: Sequence[str]) -> list[Trail]:
    """The path/route trails named in a trailhead's ``connects`` list, geometry included.

    Feeds ``trails.resolve_trail_network``: the ingest-time spatial link (issue #306) recorded
    which trails a trailhead node touches, and this reads them back so the selection draws from
    cache. Order follows ``trail_ids``; ids no longer in the cache are silently dropped.
    """
    if not trail_ids:
        return []
    rows = con.execute(
        "SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, g.geojson, "
        "t.length_km, t.attrs "
        "FROM trails t LEFT JOIN trail_geometry g ON g.id = t.id WHERE t.id = ANY(%s)",
        [list(trail_ids)],
    ).fetchall()
    by_id = {row[0]: _base_trail(row, distance_km=0.0, camp_distance_km=None) for row in rows}
    return [by_id[tid] for tid in trail_ids if tid in by_id]


# A trailhead's ``connects`` list is only the ways within a few metres of its node, so the drawn
# line stops at the first junction or gap in a trail's name. ``follow_trail_network`` keeps
# walking outward from those seeds, hop by hop, over cached rows that touch the line so far.
_FOLLOW_TOUCH_M = 12.0  # endpoints this close count as joined (OSM ways meet at a shared node)
_FOLLOW_MAX_HOPS = 25
_FOLLOW_MAX_KM = 15.0
_FOLLOW_UNNAMED = ("Trail (OSM)", "Forest road (OSM)", "Hiking route (OSM)")


def follow_trail_network(con: psycopg.Connection, seeds: Sequence[Trail]) -> list[Trail]:
    """Rows that continue ``seeds`` (not including them): same name or same road ``ref``, plus
    unnamed path / route connectors (never unnamed roads - a forest road grid would sprawl).

    Road seeds and path / route seeds are walked separately (a junction can seed both), each
    only ever adding rows of its own kind. Stops at differently-named trails (a junction is
    where the trail ends, not an invitation to wander the network), after ``_FOLLOW_MAX_HOPS``
    hops, or once the walk has added ``_FOLLOW_MAX_KM`` of line in total. Rows are consumed in
    id order against that budget, so the cap holds for a hop that returns many segments; the
    one segment that crosses it is kept whole (a line is never cut mid-way) and the rest dropped.
    """
    seen = {seed.id for seed in seeds}
    found: list[Trail] = []
    added_km = 0.0
    sql: LiteralString = """
        SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, g.geojson,
               t.length_km, t.attrs
        FROM trails t
        LEFT JOIN trail_geometry g ON g.id = t.id
        WHERE t.kind = ANY(%s) AND t.geom IS NOT NULL AND t.id <> ALL(%s)
          AND ST_DWithin(
                t.geom,
                (SELECT ST_Collect(f.geom::geometry)::geography FROM trails f WHERE f.id = ANY(%s)),
                %s)
          AND (t.name = ANY(%s)
               OR (t.attrs IS NOT NULL AND t.attrs::jsonb->>'ref' = ANY(%s))
               OR (t.kind <> 'road' AND (t.name IS NULL OR t.name = ANY(%s))))
        ORDER BY t.id
        """
    for kinds, group in (
        (["road"], [seed for seed in seeds if seed.kind == "road"]),
        (["path", "route"], [seed for seed in seeds if seed.kind != "road"]),
    ):
        frontier = group
        names = {seed.name for seed in group if seed.name and seed.name not in _FOLLOW_UNNAMED}
        refs = {str(seed.attrs["ref"]) for seed in group if seed.attrs and seed.attrs.get("ref")}
        for _ in range(_FOLLOW_MAX_HOPS):
            if not frontier or added_km >= _FOLLOW_MAX_KM:
                break
            rows = con.execute(
                sql,
                [
                    kinds,
                    list(seen),
                    [trail.id for trail in frontier],
                    _FOLLOW_TOUCH_M,
                    sorted(names),
                    sorted(refs),
                    list(_FOLLOW_UNNAMED),
                ],
            ).fetchall()
            frontier = []
            for row in rows:
                if added_km >= _FOLLOW_MAX_KM:
                    break
                trail = _base_trail(row, distance_km=0.0, camp_distance_km=None)
                if trail.id in seen:
                    continue
                seen.add(trail.id)
                frontier.append(trail)
                found.append(trail)
                added_km += trail.length_km or 0.0
                if trail.attrs and trail.attrs.get("ref"):
                    refs.add(str(trail.attrs["ref"]))
    return found


# OSM splits one real named trail into many way rows; when a card lists it (as a ``path``/
# ``route`` row, issue #306 C2) and the user selects it, stitch the sibling segments back
# together so the drawn line is the whole trail, not the one way the row happened to be.
_SEGMENT_STITCH_M = 8000.0


def trail_segments_by_name(con: psycopg.Connection, *, name: str, kind: str, ref_id: str) -> list[Trail]:
    """Every same-name, same-``kind`` trail row whose geometry runs within ``_SEGMENT_STITCH_M``
    of the row ``ref_id`` (that row included), geometry loaded. Empty if ``ref_id`` isn't cached.

    Feeds ``trails.resolve_trail_network`` for a directly-selected way/route id: OSM stores one
    row per way, so "James Irvine Trail" is a dozen rows - this gathers the run near the picked
    one. The distance bound keeps a coincidentally same-named trail in another state out.
    """
    sql: LiteralString = """
        SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, g.geojson,
               t.length_km, t.attrs
        FROM trails t
        LEFT JOIN trail_geometry g ON g.id = t.id,
             (SELECT geom FROM trails WHERE id = %s) ref
        WHERE t.name = %s AND t.kind = %s AND t.geom IS NOT NULL
          AND ST_DWithin(t.geom, ref.geom, %s)
        ORDER BY t.geom <-> ref.geom
        """
    rows = con.execute(sql, [ref_id, name, kind, _SEGMENT_STITCH_M]).fetchall()
    return [_base_trail(row, distance_km=0.0, camp_distance_km=None) for row in rows]


def region_access(
    con: psycopg.Connection, regions: Sequence[tuple[str, float, float]]
) -> dict[str, tuple[float | None, float | None, bool | None]]:
    """Nearest trailhead / campground to each ``(region_id, lat, lng)`` in km (within
    ``ACCESS_SEARCH_KM``), plus whether that nearest campsite is free-tagged.

    One batched KNN pass, scoped by ``ix_trails_trailhead_geom`` (partial, `kind = 'trailhead'`
    only - issue #397) / ``ix_campsites_geom`` - feeds the ``access`` multiplier and the card
    why-sentence (issue #306). A region with nothing cached within the search radius comes back
    ``None`` in that slot - treated as "unknown", not "remote".

    ``ranking._apply_access`` calls this on every ranking request, scoped to whatever
    ``regions`` it passes - issue #333 PR 2 considered materializing this into `regions` on the
    phenology cadence and rejected it (see `_apply_access`'s own docstring for why); it's still
    a live call.
    """
    if not regions:
        return {}
    values = ", ".join(["(%s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography)"] * len(regions))
    params: list[Any] = []
    for region_id, lat, lng in regions:
        params += [region_id, lng, lat]
    params.append(ACCESS_SEARCH_KM * 1000.0)
    params.append(ACCESS_SEARCH_KM * 1000.0)
    sql: LiteralString = f"""
        WITH r(id, g) AS (VALUES {values})
        SELECT r.id, th.dist_km, camp.dist_km, camp.free
        FROM r
        LEFT JOIN LATERAL (
            SELECT ST_Distance(t.geom, r.g) / 1000.0 AS dist_km
            FROM trails t
            WHERE t.kind = 'trailhead' AND t.geom IS NOT NULL AND ST_DWithin(t.geom, r.g, %s)
            ORDER BY t.geom <-> r.g LIMIT 1
        ) th ON true
        LEFT JOIN LATERAL (
            SELECT ST_Distance(c.geom, r.g) / 1000.0 AS dist_km, c.free
            FROM campsites c WHERE c.geom IS NOT NULL AND ST_DWithin(c.geom, r.g, %s)
            ORDER BY c.geom <-> r.g LIMIT 1
        ) camp ON true
        """
    rows = con.execute(sql, params).fetchall()
    return {
        rid: (
            round(th_km, 1) if th_km is not None else None,
            round(camp_km, 1) if camp_km is not None else None,
            camp_free,
        )
        for rid, th_km, camp_km, camp_free in rows
    }


def nearest_trail(con: psycopg.Connection, *, lat: float, lng: float, max_km: float = 2.0) -> Trail | None:
    """Nearest cached path/road/route to (``lat``, ``lng``), or None if nothing is within ``max_km``.

    Fallback for ``trails.resolve_trail_network`` (issue: "draw the real trail on trailhead
    selection") when OSM has no topological link between a trailhead node and any way/relation -
    a heuristic, not an authoritative link, so callers should label it as such. ``ST_DWithin`` +
    ``geom <-> pt`` KNN sort give true point-to-line distance off the GIST index (issue #268 -
    previously a point-to-vertex haversine over the thinned geometry).
    """
    sql: LiteralString = f"""
        WITH pt AS (SELECT {GEOG_POINT} AS g)
        SELECT t.id, t.name, t.kind, t.source, t.url, t.center_lat, t.center_lng, g.geojson,
               t.length_km, t.attrs, ST_Distance(t.geom, pt.g) / 1000.0 AS dist_km, t.forage_obs
        FROM trails t
        LEFT JOIN trail_geometry g ON g.id = t.id, pt
        WHERE t.kind IN ('path', 'road', 'route')
          AND t.geom IS NOT NULL AND ST_DWithin(t.geom, pt.g, %s)
        ORDER BY t.geom <-> pt.g
        LIMIT 1
        """
    row = con.execute(sql, [lng, lat, max_km * 1000.0]).fetchone()
    if row is None:
        return None
    return _base_trail(row, distance_km=row[10], camp_distance_km=None, forage_obs=row[11])


def place_calendar(
    con: psycopg.Connection, *, region_id: str, taxon_ids: Sequence[int] | Targets
) -> dict[int, dict[str, Any]]:
    """12-month activity for a region: total count + per-species breakdown per month.

    ``total`` always reflects every matching row, but the breakdown itself is capped to the
    top ``_CALENDAR_SPECIES_PER_MONTH`` taxa per month - with an empty ``taxon_ids`` filter
    (issue #79: "no genus selected" means every catalog genus, ~6,018 of them), an uncapped
    breakdown would both bloat the response and key `dict[str, int]` by display name, where
    two genera sharing the same label would silently overwrite each other.
    """
    source, source_params = phenology_source(as_targets(con, taxon_ids))
    rows = con.execute(
        cast(
            LiteralString,
            f"""
            SELECT month, taxon_id, cnt FROM ({source}) p
            WHERE region_id = %s
            """,
        ),
        [*source_params, region_id],
    ).fetchall()
    genera = genus_name_map(con, {row[1] for row in rows})
    calendar: dict[int, dict[str, Any]] = {month: {"total": 0, "species": {}, "icons": {}} for month in range(1, 13)}
    per_month_counts: dict[int, dict[int, int]] = {month: {} for month in range(1, 13)}
    for month, taxon_id, cnt in rows:
        calendar[month]["total"] += cnt
        per_month_counts[month][taxon_id] = cnt

    for month, counts in per_month_counts.items():
        top = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:_CALENDAR_SPECIES_PER_MONTH]
        species: dict[str, int] = {}
        icons: dict[str, str] = {}
        for taxon_id, cnt in top:
            genus = genera.get(taxon_id) or unknown_genus(taxon_id)
            label = f"{genus.name} ({genus.common_name})" if genus.common_name else genus.name
            if label in species:
                label = f"{label} #{taxon_id}"  # disambiguate a display-name collision
            species[label] = cnt
            icons[label] = genus.icon
        calendar[month]["species"] = species
        calendar[month]["icons"] = icons
    return calendar


def _time_window(months: list[int], weeks: int | None) -> tuple[str, list[Any]]:
    """The observation time filter shared by the per-destination reads: month-of-year across
    every year by default, or - with ``weeks`` - the trailing window ``alerts`` uses, so the
    "active now" sort's pins and photos match its list (issue #312)."""
    if weeks is None:
        return f"o.month IN ({sql_in(months)})", list(months)
    return "o.observed_on >= %s", [dt.date.today() - dt.timedelta(weeks=weeks)]


def recent_observations(
    con: psycopg.Connection,
    *,
    region_id: str,
    taxon_ids: Sequence[int] | Targets,
    h3_resolution: int,
    months: list[int],
    weeks: int | None = None,
    limit: int = 12,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Most recent observations in a region, newest first - the source list for photo thumbnails.

    Fetches one extra row beyond ``limit`` to cheaply detect whether a further page exists
    (issue #174), rather than a separate ``COUNT(*)`` query - trimmed back to ``limit`` before
    returning the ``(observations, has_more)`` pair. ``id`` is a tie-breaker in the ORDER BY since
    ``observed_on`` alone isn't unique - without it, LIMIT/OFFSET paging can skip or repeat rows
    whenever two observations share a date and land on opposite sides of a page boundary.
    ``weeks`` swaps the month filter for the trailing window (see ``_time_window``).
    """
    time_filter, time_params = _time_window(months, weeks)
    target_sql, target_params = target_filter(as_targets(con, taxon_ids), "o.taxon_id", "o.species_id")
    if not h3.is_valid_cell(region_id):
        return [], False
    center_lat, center_lng = grid_cell_center(region_id)
    # 1% margin: cell edges are not exactly the arcs PostGIS measures along.
    reach_m = cell_radius_km(region_id) * 1010.0
    binned = BINNED.format(resolution=h3_resolution) + BINNED_WITHIN
    rows = con.execute(
        cast(
            LiteralString,
            f"""
            SELECT o.id, o.taxon_id, o.observed_on, o.place_guess, o.uri, o.obscured
            FROM ({binned}) o
            WHERE o.region_id = %s AND {target_sql} AND {time_filter}
            ORDER BY o.observed_on DESC, o.id DESC
            LIMIT %s OFFSET %s
            """,
        ),
        [center_lng, center_lat, reach_m, region_id, *target_params, *time_params, limit + 1, offset],
    ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    genera = genus_name_map(con, {row[1] for row in rows})
    results = []
    for obs_id, taxon_id, observed_on, place_guess, uri, obscured in rows:
        name, common_name, icon = genera.get(taxon_id) or unknown_genus(taxon_id)
        results.append(
            {
                "id": obs_id,
                "taxon_id": taxon_id,
                "name": name,
                "common_name": common_name,
                "icon": icon,
                "observed_on": observed_on.isoformat() if observed_on else None,
                "place_guess": place_guess,
                "uri": uri,
                "obscured": bool(obscured),
            }
        )
    return results, has_more


def alerts(
    con: psycopg.Connection,
    *,
    taxon_ids: Sequence[int] | Targets,
    home_lat: float,
    home_lng: float,
    radius_km: float,
    h3_resolution: int,
    weeks: int = 4,
) -> list[dict[str, Any]]:
    """Regions with fresh (trailing ``weeks``) observations of target species - 'fruiting now'."""
    cutoff = (dt.date.today() - dt.timedelta(weeks=weeks)).isoformat()
    targets = as_targets(con, taxon_ids)
    target_sql, target_params = target_filter(targets)
    # Group a species target's observations under the species, everything else under its genus -
    # so the list names what was picked (issue #464).
    group_id, group_params = (
        ("CASE WHEN species_id = ANY(%s) THEN species_id ELSE taxon_id END", [list(targets.species_ids)])
        if targets.species_ids and not targets.covers_all
        else ("taxon_id", [])
    )
    # Widened by two cell radii so a cell at the edge is still read whole.
    home_cell = grid_cell(home_lat, home_lng, h3_resolution).cell_id
    reach_m = (radius_km + 2 * cell_radius_km(home_cell) * 1.2) * 1000.0
    near_params = [home_lng, home_lat, reach_m]
    binned = BINNED.format(resolution=h3_resolution) + BINNED_WITHIN
    # Centers computed once per region_id across every matching taxon (not per region+taxon
    # below) - a region with several target species shouldn't get a decoy-shifted center just
    # because one of those species' rows here happen to be entirely obscured while another's
    # aren't (Copilot review, PR #184).
    region_centers = {
        region_id: (clat, clng)
        for region_id, clat, clng in con.execute(
            cast(
                LiteralString,
                f"""
                SELECT region_id, {CENTER_LAT} AS center_lat, {CENTER_LNG} AS center_lng
                FROM ({binned})
                WHERE observed_on >= %s AND {target_sql}
                GROUP BY region_id
                """,
            ),
            [*near_params, cutoff, *target_params],
        ).fetchall()
    }
    rows = con.execute(
        cast(
            LiteralString,
            f"""
            SELECT region_id,
                   {group_id} AS group_id, count(*) AS cnt,
                   max(observed_on) AS last_seen,
                   (array_agg(place_guess ORDER BY observed_on DESC))[1] AS place_guess,
                   (array_agg(uri ORDER BY observed_on DESC))[1] AS uri,
                   (array_agg(obscured ORDER BY observed_on DESC))[1] AS obscured
            FROM ({binned})
            WHERE observed_on >= %s AND {target_sql}
            GROUP BY region_id, group_id
            """,
        ),
        [*group_params, *near_params, cutoff, *target_params],
    ).fetchall()
    genera = genus_name_map(con, {row[1] for row in rows})

    by_region: dict[str, dict[str, Any]] = {}
    for region_id, taxon_id, cnt, last_seen, place_guess, uri, obscured in rows:
        clat, clng = region_centers[region_id]
        dist = haversine_km(home_lat, home_lng, clat, clng)
        if dist > radius_km:
            continue
        entry = by_region.setdefault(
            region_id,
            {
                "region_id": region_id,
                "center_lat": clat,
                "center_lng": clng,
                "distance_km": round(dist, 1),
                "total": 0,
                "species": [],
            },
        )
        entry["total"] += cnt
        name, common_name, icon = genera.get(taxon_id) or unknown_genus(taxon_id)
        entry["species"].append(
            {
                "taxon_id": taxon_id,
                "name": name,
                "common_name": common_name,
                "icon": icon,
                "count": cnt,
                "last_seen": str(last_seen),
                "place_guess": place_guess,
                "uri": uri,
                "obscured": obscured or False,
            }
        )
    recent_rain = region_precip(con, by_region.keys())
    fires = fire_near(con, lat=home_lat, lng=home_lng, radius_km=radius_km + 30.0) if by_region else []
    for region_id, entry in by_region.items():
        rain = recent_rain.get(region_id, {})
        entry["precip_recent_7d_mm"] = rain.get("precip_7d_mm")
        entry["precip_recent_14d_mm"] = rain.get("precip_14d_mm")
        entry["precip_recent_30d_mm"] = rain.get("precip_30d_mm")
        # `fires` carries distance_km relative to home; re-measure to this region and copy each
        # hit so the card shows the distance from the region, not from home.
        region_fires: list[FireNear] = []
        for fire in fires:
            gap = haversine_km(entry["center_lat"], entry["center_lng"], fire.center_lat, fire.center_lng)
            if gap <= 30.0:
                region_fires.append(replace(fire, distance_km=round(gap, 1)))
        entry["fire_nearby"] = sorted(region_fires, key=lambda fire: fire.distance_km)[:5]
    results = list(by_region.values())
    results.sort(key=lambda region: region["total"], reverse=True)
    return results


def precise_observations(
    con: psycopg.Connection,
    *,
    taxon_ids: Sequence[int] | Targets,
    lat: float,
    lng: float,
    radius_km: float,
    months: list[int],
    weeks: int | None = None,
) -> list[dict[str, Any]]:
    """Individually-plottable observations within ``radius_km`` of ``lat``/``lng`` whose cached
    coordinate is known-precise (``obscured = false``, i.e. live-verified against iNat, not a
    randomized geoprivacy decoy - see ``ingest.resync``). Everything ``NULL``/``true`` stays out
    of this path entirely and is only ever shown via the coarse region circle (issue #161) - this
    query never widens what a caller already sees, since ``obscured = false`` is exactly the
    subset iNat itself already publishes as an exact point.

    Index-backed ``ST_DWithin`` on ``geom`` for the radius cut (issue #268), and
    (unlike the original version) called with a *destination's* coordinates rather than home's -
    the frontend scopes this to whichever region is currently focused (see map.ts's
    ``regionRadiusKm``), not the whole search radius. No row cap, matching the ``camps_near``/
    ``trails_near``/``land_near`` precedent (those have never had one) - the old radius-wide
    version's 3000-row cap existed to bound a fetch that could span the entire map at once; a
    single destination's own footprint can't realistically produce that.

    ``weeks`` swaps the month filter for the trailing window (see ``_time_window``), so the pins
    match the "active now" list instead of burying its few recent finds under every historical
    one (issue #312).
    """
    time_filter, time_params = _time_window(months, weeks)
    target_sql, target_params = target_filter(as_targets(con, taxon_ids), "o.taxon_id", "o.species_id")
    rows = con.execute(
        cast(
            LiteralString,
            f"""
            WITH pt AS (SELECT {GEOG_POINT} AS g)
            SELECT o.id, o.taxon_id, o.lat, o.lng, o.observed_on, o.uri, o.taxon_name, o.taxon_common_name
            FROM observations o, pt
            WHERE o.quality_grade = 'research' AND o.obscured = FALSE
              AND o.geom IS NOT NULL AND ST_DWithin(o.geom, pt.g, %s)
              AND {target_sql} AND {time_filter}
            ORDER BY o.observed_on DESC
            """,
        ),
        [lng, lat, radius_km * 1000.0, *target_params, *time_params],
    ).fetchall()
    genera = genus_name_map(con, {row[1] for row in rows})

    results = []
    for obs_id, taxon_id, obs_lat, obs_lng, observed_on, uri, taxon_name, taxon_common_name in rows:
        name, common_name, icon = genera.get(taxon_id) or unknown_genus(taxon_id)
        results.append(
            {
                "id": obs_id,
                "taxon_id": taxon_id,
                "name": name,
                "common_name": common_name,
                "icon": icon,
                "lat": obs_lat,
                "lng": obs_lng,
                "observed_on": observed_on.isoformat() if observed_on else None,
                "uri": uri,
                "taxon_name": taxon_name,
                "taxon_common_name": taxon_common_name,
            }
        )
    return results
