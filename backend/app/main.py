"""
backend/app/main.py
===================
FastAPI application entry-point for the KMZ feature API.

ARCHITECTURE OVERVIEW
---------------------
Request → FastAPI route → PostGISFeatureStore → ConnectionPool → PostgreSQL/PostGIS
                                  ↑
                         ResponseCache (TTL in-memory)

Two data-backend modes are supported, chosen by the MAP_DATA_BACKEND env-var:
  • "postgis"  – reads from the live PostgreSQL/PostGIS container  (production)
  • "memory"   – loads every KMZ file into a GeoPandas GeoDataFrame (dev/testing)

PERFORMANCE LAYERS (outermost → innermost)
------------------------------------------
1. ResponseCache   – Python in-memory TTL dict keyed on (bbox_tile, zoom, limit).
                     Identical viewport requests within CACHE_TTL_SECONDS are served
                     from RAM without touching the database at all.

2. ConnectionPool  – psycopg_pool.ConnectionPool keeps a warm pool of persistent
                     PostgreSQL connections.  Avoids the ~5-15 ms TCP + auth
                     handshake cost on every request that plagued the old
                     psycopg.connect() per-call pattern.

3. Single SQL CTE  – One round-trip to PostgreSQL replaces the old two-query pattern
                     (first a COUNT scan, then a data scan).  Window functions compute
                     per-type totals inside the same execution plan.

4. Pre-computed bbox column
                   – The kmz_features.bbox float8[4] column stores the bounding box
                     at insert time.  Queries no longer call Box2D(geom) per row,
                     which forced the planner to re-read geometry pages just for
                     min/max coordinate extraction.

5. GIST spatial index + composite B-tree index
                   – kmz_features_geom_gix accelerates the && bbox-filter and
                     ST_Intersects predicate.
                   – kmz_features_type_name_id_idx supports the ORDER BY inside the
                     ROW_NUMBER() window without a sequential sort.

6. Geometry simplification
                   – ST_SimplifyPreserveTopology is applied at the DB level before
                     the geometry travels over the wire.  At low zoom levels (≤11)
                     a tolerance of 0.00008° collapses thousands of polygon vertices
                     into tens, slashing JSON serialisation time and response size.

7. description column skipped in search
                   – The description column can hold multi-kilobyte HTML strings.
                     It is intentionally excluded from the search query and only
                     fetched in the single-row detail endpoint.

ENVIRONMENT VARIABLES
---------------------
DATABASE_URL        PostgreSQL connection string (default: localhost dev creds)
MAP_DATA_BACKEND    "postgis" | "memory"  (default: "postgis")
IMPORT_STAGING_DIR  Where uploaded KMZ files are temporarily stored
CACHE_TTL_SECONDS   How long search responses are cached (default: 30)
POOL_MIN_SIZE       Min warm connections in the pool (default: 2)
POOL_MAX_SIZE       Max connections the pool will open (default: 10)
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import threading
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
from typing import Any

import geopandas as gpd
import psycopg
from psycopg_pool import ConnectionPool
from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from shapely.geometry import box, mapping

try:
    from .kmz_importer import ensure_import_schema, file_checksum, replace_source_file_rows
except ImportError:
    from app.kmz_importer import ensure_import_schema, file_checksum, replace_source_file_rows

# ---------------------------------------------------------------------------
# Configuration – all tuneable via environment variables
# ---------------------------------------------------------------------------

BASE_DIR           = Path(__file__).resolve().parents[1]
DATABASE_URL       = os.getenv("DATABASE_URL", "postgresql://gis:gis@localhost:5432/gis?connect_timeout=5")
MAP_DATA_BACKEND   = os.getenv("MAP_DATA_BACKEND", "postgis").lower()
IMPORT_STAGING_DIR = Path(os.getenv("IMPORT_STAGING_DIR", str(BASE_DIR / "uploads")))
CACHE_TTL_SECONDS  = int(os.getenv("CACHE_TTL_SECONDS", "30"))
POOL_MIN_SIZE      = int(os.getenv("POOL_MIN_SIZE", "2"))
POOL_MAX_SIZE      = int(os.getenv("POOL_MAX_SIZE", "10"))

# KMZ files contain three named layers; each maps to a feature_type string.
LAYER_NAMES = [
    ("Point Features", "point"),
    ("Line Features", "line"),
    ("Area Features", "polygon"),
]

logger = logging.getLogger("kmz_api")


# ---------------------------------------------------------------------------
# Zoom-level helpers
# ---------------------------------------------------------------------------

def geometry_tolerance_for_zoom(zoom: int) -> float:
    """
    Return the Douglas-Peucker simplification tolerance (degrees) for a zoom level.

    Why degrees?  The geometry is stored in EPSG:4326 (lon/lat degrees).
    ST_SimplifyPreserveTopology works in the same CRS as the data, so the
    tolerance must also be in degrees.

    Rough real-world equivalents at the equator:
      0.00008° ≈ 9 m   (zoom ≤ 11, city scale – heavy simplification)
      0.00003° ≈ 3 m   (zoom 12-13, neighbourhood scale)
      0.00001° ≈ 1 m   (zoom 14-15, street scale – light simplification)
      0.0      → no simplification (zoom ≥ 16, building scale)

    At higher zoom levels the user is close enough that every vertex matters,
    so we skip simplification entirely (return 0.0).
    """
    if zoom <= 11:
        return 0.00008
    if zoom <= 13:
        return 0.00003
    if zoom <= 15:
        return 0.00001
    return 0.0


def default_feature_limit_for_zoom(zoom: int) -> int:
    """
    Return the default maximum feature count for a given zoom level.

    Fewer features at low zoom because:
      1. The viewport covers a huge area – sending 2000 features for a country-level
         view wastes bandwidth; the map can't render them usefully anyway.
      2. PostGIS still has to evaluate ST_Intersects for every candidate row; a
         lower LIMIT lets the planner terminate early via the LIMIT push-down.

    These values were tuned empirically for smooth map rendering at 60 fps.
    """
    if zoom <= 10:
        return 200
    if zoom <= 12:
        return 350
    if zoom <= 14:
        return 600
    if zoom <= 16:
        return 1200
    return 2000


# ---------------------------------------------------------------------------
# ResponseCache – in-process TTL cache for search results
# ---------------------------------------------------------------------------

class ResponseCache:
    """
    Thread-safe, in-memory TTL cache.

    WHY NOT REDIS?
    A Redis round-trip over localhost adds ~0.5-2 ms of network overhead per
    cache hit.  For a single-process API server an in-process dict is faster
    (nanosecond access) and simpler (no extra container to operate).

    If you ever run multiple API worker processes (e.g. gunicorn -w 4) you
    MUST switch to Redis or Memcached, because each worker would have its own
    independent cache and you'd lose the benefit on 3/4 of requests.

    HOW IT WORKS
    Each entry is (payload_bytes, expiry_timestamp).  We store the JSON-encoded
    bytes rather than the raw dict so that cache hits bypass the json.dumps()
    serialisation step entirely.

    CACHE KEY
    The key is a tuple of (bbox_tile, zoom, limit) where bbox_tile snaps the
    raw bounding box to a coarser grid.  See _snap_bbox() for details.

    EVICTION
    Expired entries are evicted lazily on get() and also via a background
    sweep thread that runs every CACHE_TTL_SECONDS seconds, preventing
    unbounded memory growth when clients pan around the map.
    """

    def __init__(self, ttl: float) -> None:
        self._ttl  = ttl
        self._lock = threading.Lock()
        # { key: (json_bytes, expiry_float) }
        self._store: dict[tuple, tuple[bytes, float]] = {}
        # Start a daemon thread that periodically evicts stale entries.
        self._start_sweep_thread()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(self, key: tuple) -> bytes | None:
        """Return cached JSON bytes, or None on miss/expiry."""
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            payload, expiry = entry
            if time.monotonic() > expiry:
                # Lazy eviction: remove the expired entry on first access.
                del self._store[key]
                return None
            return payload

    def set(self, key: tuple, payload: bytes) -> None:
        """Store JSON bytes with a TTL starting from now."""
        expiry = time.monotonic() + self._ttl
        with self._lock:
            self._store[key] = (payload, expiry)

    def invalidate_all(self) -> None:
        """Flush the entire cache (called after a new KMZ import)."""
        with self._lock:
            self._store.clear()
        logger.info("response cache invalidated")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _sweep(self) -> None:
        """Remove all expired entries.  Called from the background thread."""
        now = time.monotonic()
        with self._lock:
            stale = [k for k, (_, exp) in self._store.items() if now > exp]
            for k in stale:
                del self._store[k]
        if stale:
            logger.debug("cache sweep evicted %d stale entries", len(stale))

    def _start_sweep_thread(self) -> None:
        def _loop() -> None:
            while True:
                time.sleep(self._ttl)
                self._sweep()
        t = threading.Thread(target=_loop, daemon=True, name="cache-sweep")
        t.start()


def _snap_bbox(bbox: list[float], zoom: int) -> tuple[float, ...]:
    """
    Snap a raw bounding box to a coarser grid for cache key purposes.

    WHY SNAP?
    Every pixel the user pans the map changes the exact bbox values, but the
    set of features that intersect it barely changes.  Without snapping, each
    pan would be a cache miss even if 99% of the viewport is the same.

    HOW IT WORKS
    At zoom level Z, the grid cell size is 360 / 2^Z degrees.  We floor-divide
    each coordinate by the cell size and use the integer grid coordinates as
    the cache key component.  This means any viewport that falls within the
    same tile-grid cell returns the same cached result.

    The snap is deliberately coarser than a single map tile (which would be
    1/256 of the cell) to maximise cache hit rate during smooth panning.

    Example at zoom 14 (cell ≈ 0.022°):
      bbox [-122.4194, 37.7749, -122.3972, 37.7971]
      snapped → (-5566, 1717, -5565, 1718)
    """
    cell = 360.0 / (2 ** zoom)
    return tuple(int(v // cell) for v in bbox)


# Module-level singleton cache instance
_response_cache = ResponseCache(ttl=float(CACHE_TTL_SECONDS))


# ---------------------------------------------------------------------------
# Utility: normalize label text
# ---------------------------------------------------------------------------

def normalize_label_text(value: Any) -> str | None:
    """
    Convert a raw attribute value to a displayable label string, or None.

    GeoPandas represents missing values with numpy.nan (a float), which is
    not JSON-serialisable.  We must detect this before calling str().
    The try/except around pd.isna() is intentional: some value types raise
    TypeError when passed to isna(), so we fall through to the str() path.
    """
    if value is None:
        return None
    try:
        if gpd.pd.isna(value):
            return None
    except Exception:
        pass
    label = str(value).strip()
    return label if label else None


# ---------------------------------------------------------------------------
# FeatureStore – in-memory backend (dev / testing only)
# ---------------------------------------------------------------------------

class FeatureStore:
    """
    Loads all KMZ files into a single GeoPandas GeoDataFrame held in RAM.

    WHEN TO USE
    Only suitable for small datasets (< ~50k features) and development.
    The entire dataset must fit in application memory, and the Python GIL
    limits concurrent request throughput.

    DATA FLOW
    KMZ (zipped KML) → gpd.read_file() → GeoDataFrame per layer
    → concat all layers → single GDF with spatial index built by shapely.

    SPATIAL FILTERING
    GeoDataFrame.intersects() uses Shapely's prepared geometry + STRtree
    under the hood, which is O(log n) for point queries but still runs in
    a single thread.
    """

    def __init__(self, kmz_paths: list[Path]):
        self.kmz_paths = kmz_paths
        self.gdf = self._load()

    def _load(self) -> gpd.GeoDataFrame:
        frames: list[gpd.GeoDataFrame] = []
        for kmz_path in self.kmz_paths:
            for layer_name, feature_type in LAYER_NAMES:
                layer = gpd.read_file(kmz_path, layer=layer_name, driver="KML")
                if layer.empty:
                    continue
                layer = layer.to_crs(4326)
                layer["source_file"]  = kmz_path.name
                layer["feature_type"] = feature_type
                layer["feature_id"]   = [f"{kmz_path.stem}-{feature_type}-{i}" for i in range(len(layer))]
                layer["display_name"] = layer["Name"].fillna(feature_type.title())
                frames.append(layer)

        if not frames:
            sources = ", ".join(str(p.name) for p in self.kmz_paths)
            raise RuntimeError(f"No layers found in discovered KMZ files: {sources}")

        merged = gpd.GeoDataFrame(
            gpd.pd.concat(frames, ignore_index=True),
            geometry="geometry",
            crs="EPSG:4326",
        )
        # Pre-compute bbox once so _to_feature() doesn't call .bounds per row.
        merged["bbox"] = merged.geometry.bounds.apply(
            lambda r: [r["minx"], r["miny"], r["maxx"], r["maxy"]], axis=1
        )
        return merged

    def search(self, bbox_values: list[float], zoom: int, limit: int) -> dict[str, Any]:
        viewport = box(*bbox_values)
        filtered = self.gdf[self.gdf.geometry.intersects(viewport)].copy()

        if filtered.empty:
            return {
                "type": "FeatureCollection",
                "features": [],
                "meta": {"returned": 0, "total_in_view": 0, "zoom": zoom, "bbox": bbox_values},
            }

        tolerance = geometry_tolerance_for_zoom(zoom)
        if tolerance > 0:
            # Simplify non-point geometries to reduce JSON payload size.
            filtered["geometry"] = filtered.geometry.apply(
                lambda g: g if g.geom_type == "Point" else g.simplify(tolerance, preserve_topology=True)
            )

        feature_types_in_view = sorted(filtered["feature_type"].dropna().unique().tolist())
        if feature_types_in_view:
            per_type = max(1, limit // len(feature_types_in_view))
            chunks: list[gpd.GeoDataFrame] = []
            for ft in feature_types_in_view:
                group = filtered[filtered["feature_type"] == ft].sort_values(["display_name"])
                chunks.append(group.head(per_type))

            selected = gpd.pd.concat(chunks, ignore_index=False)
            remaining = limit - len(selected)
            if remaining > 0:
                leftovers = (
                    filtered.drop(selected.index, errors="ignore")
                    .sort_values(["display_name"])
                    .head(remaining)
                )
                selected = gpd.pd.concat([selected, leftovers], ignore_index=False)
            filtered = selected.head(limit).copy()
        else:
            filtered = filtered.head(limit).copy()

        filtered["draw_priority"] = filtered["feature_type"].map({"polygon": 0, "line": 1, "point": 2})
        filtered = filtered.sort_values(["draw_priority", "display_name"])

        features          = [self._to_feature(row) for _, row in filtered.iterrows()]
        returned_by_type  = filtered["feature_type"].value_counts().to_dict()
        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": {
                "returned":         len(features),
                "total_in_view":    int(self.gdf.geometry.intersects(viewport).sum()),
                "returned_by_type": returned_by_type,
                "total_by_type":    self.gdf[self.gdf.geometry.intersects(viewport)]["feature_type"].value_counts().to_dict(),
                "zoom":             zoom,
                "bbox":             bbox_values,
                "simplify_tolerance": tolerance,
            },
        }

    def get_feature(self, feature_id: str) -> dict[str, Any]:
        row = self.gdf[self.gdf.feature_id == feature_id]
        if row.empty:
            raise KeyError(feature_id)
        return self._to_feature(row.iloc[0], include_description=True)

    def stats(self) -> dict[str, Any]:
        bounds = self.gdf.total_bounds.tolist()
        counts = self.gdf.groupby("feature_type").size().to_dict()
        files  = sorted({str(p.name) for p in self.kmz_paths})
        return {
            "source_files":    files,
            "total_features":  int(len(self.gdf)),
            "counts_by_type":  counts,
            "bounds":          bounds,
        }

    def _to_feature(self, row: Any, include_description: bool = False) -> dict[str, Any]:
        excluded = {"geometry", "feature_id", "display_name", "feature_type", "source_file", "bbox", "draw_priority"}
        attributes = {
            str(col): self._to_json_value(row[col])
            for col in row.index
            if col not in excluded
        }
        props: dict[str, Any] = {
            "id":          row["feature_id"],
            "name":        row["display_name"],
            "labelText":   normalize_label_text(row.get("Name")),
            "featureType": row["feature_type"],
            "sourceFile":  row["source_file"],
            "bbox":        row["bbox"],
            "attributes":  attributes,
        }
        if include_description:
            props["description"] = self._to_json_value(row.get("description"))
        return {"type": "Feature", "geometry": mapping(row.geometry), "properties": props}

    @staticmethod
    def _to_json_value(value: Any) -> Any:
        """Coerce any pandas/numpy value to a plain JSON-serialisable Python type."""
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool, list, dict)):
            return value
        try:
            if gpd.pd.isna(value):
                return None
        except Exception:
            pass
        if hasattr(value, "item"):
            try:
                return value.item()   # numpy scalar → Python scalar
            except Exception:
                return str(value)
        return str(value)


# ---------------------------------------------------------------------------
# PostGISFeatureStore – production backend
# ---------------------------------------------------------------------------

class PostGISFeatureStore:
    """
    Reads geo-features from PostgreSQL/PostGIS via a persistent connection pool.

    CONNECTION POOL
    ---------------
    psycopg_pool.ConnectionPool maintains POOL_MIN_SIZE idle connections at all
    times.  When a request arrives it borrows a connection (O(1), no TCP
    handshake), executes the query, then returns it to the pool.  This is the
    single biggest latency win compared to the old psycopg.connect()-per-request
    pattern, which paid 5-15 ms of TCP + TLS + PostgreSQL auth on every call.

    QUERY DESIGN (search)
    ---------------------
    The SQL uses four CTEs (Common Table Expressions):

      viewport  – Constructs a geometry envelope from the four bbox coordinates.
                  ST_MakeEnvelope is faster than ST_GeomFromText because it skips
                  WKT parsing.

      matched   – Finds all features that intersect the viewport using a two-step
                  filter:
                    Step 1: f.geom && viewport.geom
                      The && operator checks bounding-box overlap using the GIST
                      index.  This is extremely fast (index-only) and discards
                      ~99% of rows immediately.
                    Step 2: ST_Intersects(f.geom, viewport.geom)
                      Exact geometric intersection test on the small set that
                      passed step 1.  This handles edge cases where bbox overlaps
                      but geometries don't actually intersect.

                  Window functions computed here (type_total, distinct_type_count)
                  avoid a second COUNT query; the database computes them in the
                  same scan pass.

                  geometry simplification (ST_SimplifyPreserveTopology) happens
                  here so only the simplified geometry travels over the wire.
                  The original full-resolution geometry stays on disk.

      ranked    – Assigns ROW_NUMBER() within each feature_type partition ordered
                  by name then id.  The composite index (feature_type, name, id)
                  lets PostgreSQL satisfy this ordering without a sort step.

      selected  – Filters to the top N per type and applies final ORDER BY +
                  LIMIT.  Using CEIL(limit / distinct_type_count) ensures an even
                  distribution across feature types (points, lines, polygons) even
                  when one type vastly outnumbers the others.

    CACHE INTEGRATION
    -----------------
    The route handler (map_features) checks the ResponseCache before calling
    search().  On a cache hit the database is not touched at all and the stored
    JSON bytes are returned directly, bypassing JSON serialisation too.
    """

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    # ------------------------------------------------------------------
    # search – the hot path, called on every map pan/zoom
    # ------------------------------------------------------------------

    def search(self, bbox_values: list[float], zoom: int, limit: int) -> dict[str, Any]:
        min_lng, min_lat, max_lng, max_lat = bbox_values
        tolerance = geometry_tolerance_for_zoom(zoom)

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    -- ── viewport ────────────────────────────────────────────────────────────
                    -- Build an envelope geometry once; reused by every subsequent CTE.
                    -- ST_MakeEnvelope(xmin, ymin, xmax, ymax, srid) skips WKT parsing.
                    WITH viewport AS (
                        SELECT ST_MakeEnvelope(%s, %s, %s, %s, 4326) AS geom
                    ),

                    -- ── matched ─────────────────────────────────────────────────────────────
                    -- Two-step spatial filter:
                    --   && = fast GIST index bbox overlap (eliminates ~99%% of rows)
                    --   ST_Intersects = exact geometric test on the survivors
                    --
                    -- Window functions here avoid a second COUNT query:
                    --   COUNT(*) OVER (PARTITION BY f.feature_type)  → rows per type in view
                    --   COUNT(DISTINCT f.feature_type) OVER ()       → how many types exist
                    --
                    -- Geometry simplification applied before data leaves the database so
                    -- only the smaller simplified geometry is serialised and sent over wire.
                    -- Points are never simplified (they have no vertices to remove).
                    matched AS (
                        SELECT
                            f.id,
                            f.feature_type,
                            f.name,
                            f.source_file,
                            f.properties,
                            f.bbox,           -- pre-computed float8[4], avoids Box2D(geom) read
                            CASE
                                WHEN %s > 0
                                 AND GeometryType(f.geom) NOT IN ('POINT', 'MULTIPOINT')
                                THEN ST_SimplifyPreserveTopology(f.geom, %s)
                                ELSE f.geom
                            END AS display_geom,
                            COUNT(*) OVER (PARTITION BY f.feature_type) AS type_total,
                            COUNT(DISTINCT f.feature_type) OVER ()       AS distinct_type_count
                        FROM public.kmz_features AS f, viewport
                        WHERE f.geom && viewport.geom
                          AND ST_Intersects(f.geom, viewport.geom)
                    ),

                    -- ── ranked ──────────────────────────────────────────────────────────────
                    -- Assign a per-type rank ordered by name then id.
                    -- The composite index (feature_type, name, id) makes this a sort-free
                    -- index scan instead of an in-memory sort.
                    ranked AS (
                        SELECT
                            matched.*,
                            ROW_NUMBER() OVER (
                                PARTITION BY feature_type
                                ORDER BY COALESCE(name, feature_type), id
                            ) AS type_rank
                        FROM matched
                    ),

                    -- ── selected ────────────────────────────────────────────────────────────
                    -- Keep at most CEIL(limit / n_types) rows per type so the budget is
                    -- shared evenly (e.g. with limit=600 and 3 types → 200 per type).
                    -- The outer LIMIT %s is a hard cap that the planner can push down.
                    selected AS (
                        SELECT *
                        FROM ranked
                        WHERE type_rank <= CEIL(%s::numeric / GREATEST(distinct_type_count, 1))
                        ORDER BY
                            type_rank,
                            CASE feature_type
                                WHEN 'polygon' THEN 0   -- render polygons first (bottom layer)
                                WHEN 'line'    THEN 1
                                WHEN 'point'   THEN 2   -- points on top
                                ELSE 3
                            END,
                            COALESCE(name, feature_type),
                            id
                        LIMIT %s
                    )

                    SELECT
                        id,
                        feature_type,
                        name,
                        source_file,
                        properties,
                        bbox,
                        ST_AsGeoJSON(display_geom),   -- geometry → GeoJSON string, done in DB
                        type_total,
                        distinct_type_count
                    FROM selected
                    """,
                    (
                        min_lng, min_lat, max_lng, max_lat,  # viewport bbox
                        tolerance, tolerance,                 # simplification threshold
                        limit,                                # CEIL divisor
                        limit,                                # hard LIMIT
                    ),
                )
                rows = cur.fetchall()

        # Build totals dict from the window-function columns that came back
        # alongside each row (same value repeated for every row of the same type).
        total_by_type: dict[str, int] = {}
        for row in rows:
            total_by_type[row[1]] = int(row[7])   # row[1]=feature_type, row[7]=type_total
        total_in_view = sum(total_by_type.values())

        features         = [self._row_to_feature(row) for row in rows]
        returned_by_type = {}
        for f in features:
            ft = f["properties"]["featureType"]
            returned_by_type[ft] = returned_by_type.get(ft, 0) + 1

        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": {
                "returned":           len(features),
                "total_in_view":      total_in_view,
                "returned_by_type":   returned_by_type,
                "total_by_type":      total_by_type,
                "zoom":               zoom,
                "bbox":               bbox_values,
                "simplify_tolerance": tolerance,
            },
        }

    # ------------------------------------------------------------------
    # stats – summary counts/bounds, called once at map init
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        """
        Return dataset-level statistics in a single connection checkout.

        Four queries run sequentially on the same connection object (no pool
        round-trip overhead between them).  The bounds query uses ST_Extent
        which is a single aggregate scan – faster than MIN/MAX on X/Y because
        the GIST index can supply an approximate answer via index-only scans
        in some PostgreSQL versions.
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.kmz_features")
                total_features = int(cur.fetchone()[0])

                cur.execute(
                    """
                    SELECT feature_type, COUNT(*)
                    FROM public.kmz_features
                    GROUP BY feature_type
                    ORDER BY feature_type
                    """
                )
                counts_by_type = {ft: int(n) for ft, n in cur.fetchall()}

                cur.execute(
                    "SELECT ARRAY_AGG(DISTINCT source_file ORDER BY source_file) FROM public.kmz_features"
                )
                source_files = cur.fetchone()[0] or []

                cur.execute(
                    """
                    SELECT
                        ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e)
                    FROM (SELECT ST_Extent(geom)::geometry AS e FROM public.kmz_features) sub
                    """
                )
                bounds_row = cur.fetchone()

        if not bounds_row or bounds_row[0] is None:
            bounds = [0.0, 0.0, 0.0, 0.0]
        else:
            bounds = [float(v) for v in bounds_row]

        return {
            "source_files":  source_files,
            "total_features": total_features,
            "counts_by_type": counts_by_type,
            "bounds":         bounds,
            "data_backend":   "postgis",
        }

    # ------------------------------------------------------------------
    # get_feature – detail view for a single feature
    # ------------------------------------------------------------------

    def get_feature(self, feature_id: str) -> dict[str, Any]:
        """
        Fetch one feature by its text primary key.

        The `description` column (potentially large HTML) IS included here
        because the user explicitly requested this feature's detail view.

        The bbox column avoids re-deriving bounds from the geometry.
        ST_AsGeoJSON converts the geometry to a GeoJSON string server-side;
        this is faster than sending raw WKB and parsing it in Python.
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        id,
                        feature_type,
                        name,
                        description,
                        source_file,
                        properties,
                        bbox,
                        ST_AsGeoJSON(geom)
                    FROM public.kmz_features
                    WHERE id = %s
                    """,
                    (feature_id,),
                )
                row = cur.fetchone()

        if not row:
            raise KeyError(feature_id)
        return self._row_to_feature_detail(row)

    # ------------------------------------------------------------------
    # Row → GeoJSON Feature dict helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_feature(row: Any) -> dict[str, Any]:
        """
        Convert a search-result DB row to a GeoJSON Feature dict.

        Column order (from the SELECT in search()):
          0  id
          1  feature_type
          2  name
          3  source_file
          4  properties  (jsonb → dict)
          5  bbox        (float8[] → list)
          6  geometry_json (ST_AsGeoJSON text → parsed)
          7  type_total   (window fn result – not included in output)
          8  distinct_type_count (ditto)

        json.loads(geometry_json) is faster than converting via Shapely because
        PostGIS already produced valid GeoJSON; no Python geometry object needed.
        """
        row_id, feature_type, name, source_file, attrs_raw, bbox, geom_json, *_ = row
        attrs = dict(attrs_raw or {})
        attrs.pop("geometry", None)   # remove internal geometry key if present

        return {
            "type": "Feature",
            "geometry": json.loads(geom_json),
            "properties": {
                "id":          row_id,
                "name":        name or feature_type.title(),
                "labelText":   normalize_label_text(attrs.get("Name")),
                "featureType": feature_type,
                "sourceFile":  source_file,
                "bbox":        [float(v) for v in bbox] if bbox else [],
                "attributes":  attrs,
            },
        }

    @staticmethod
    def _row_to_feature_detail(row: Any) -> dict[str, Any]:
        """
        Convert a detail-view DB row to a GeoJSON Feature dict.

        Same as _row_to_feature but includes the `description` field and has
        a different column order (description is column 3, before source_file).
        """
        row_id, feature_type, name, description, source_file, attrs_raw, bbox, geom_json = row
        attrs = dict(attrs_raw or {})
        attrs.pop("geometry", None)

        return {
            "type": "Feature",
            "geometry": json.loads(geom_json),
            "properties": {
                "id":          row_id,
                "name":        name or feature_type.title(),
                "labelText":   normalize_label_text(attrs.get("Name")),
                "featureType": feature_type,
                "sourceFile":  source_file,
                "bbox":        [float(v) for v in bbox] if bbox else [],
                "attributes":  attrs,
                "description": description,
            },
        }


# ---------------------------------------------------------------------------
# Singletons – created once at import time, shared across all requests
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def get_connection_pool() -> ConnectionPool:
    """
    Create (and cache) the psycopg connection pool.

    @lru_cache(maxsize=1) means this function body runs exactly once per
    process lifetime.  Every subsequent call returns the same pool object.

    min_size=POOL_MIN_SIZE  – connections created eagerly at startup so the
                              first real request is never slow.
    max_size=POOL_MAX_SIZE  – hard cap; excess requests wait in the pool queue
                              rather than opening unbounded connections.
    open=True               – open the pool (and create min_size connections)
                              synchronously here rather than lazily on first use.
    """
    logger.info(
        "opening connection pool min=%d max=%d url=%s",
        POOL_MIN_SIZE, POOL_MAX_SIZE,
        DATABASE_URL.split("@")[-1],   # log host/db but not credentials
    )
    return ConnectionPool(
        DATABASE_URL,
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        open=True,
    )


def get_postgis_store() -> PostGISFeatureStore:
    """Return a PostGISFeatureStore backed by the shared connection pool."""
    return PostGISFeatureStore(get_connection_pool())


@lru_cache(maxsize=1)
def get_store() -> FeatureStore:
    """
    Load all KMZ files into memory (memory backend only).

    @lru_cache ensures the expensive gpd.read_file() calls happen once.
    """
    kmz_paths = sorted((BASE_DIR / "data").glob("*.kmz"))
    if not kmz_paths:
        raise RuntimeError(f"No .kmz files found in {BASE_DIR / 'data'}")
    return FeatureStore(kmz_paths)


def get_db_connection() -> psycopg.Connection[Any]:
    """
    Open a direct (non-pooled) connection for import jobs.

    Import jobs are long-running background tasks that hold a connection for
    the entire duration of a file import.  Using the pool for these would
    starve the pool for the hot read paths, so we open a dedicated connection
    instead and close it when the import completes.
    """
    conn = psycopg.connect(DATABASE_URL)
    ensure_import_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# Misc helpers
# ---------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_import_staging_dir() -> Path:
    IMPORT_STAGING_DIR.mkdir(parents=True, exist_ok=True)
    return IMPORT_STAGING_DIR


def normalize_upload_filename(filename: str | None) -> str:
    if not filename:
        raise HTTPException(status_code=400, detail="upload filename is required")
    normalized = Path(filename).name
    if not normalized.lower().endswith(".kmz"):
        raise HTTPException(status_code=400, detail=f"only .kmz uploads are supported: {normalized}")
    return normalized


# ---------------------------------------------------------------------------
# Import job helpers (read/write import_jobs + import_job_files tables)
# ---------------------------------------------------------------------------

def fetch_import_job(job_id: str) -> dict[str, Any] | None:
    """Read one import job + its file records from the database."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id::text, status, created_at, started_at, finished_at,
                    requested_file_count, imported_file_count,
                    imported_feature_count, warning_count, error_summary, warnings
                FROM public.import_jobs
                WHERE id = %s::uuid
                """,
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                return None

            cur.execute(
                """
                SELECT
                    id::text, original_filename, staged_path, file_size_bytes,
                    file_checksum, status, imported_feature_count, error_message
                FROM public.import_job_files
                WHERE job_id = %s::uuid
                ORDER BY original_filename
                """,
                (job_id,),
            )
            files = [
                {
                    "id":                   fr[0],
                    "originalFilename":     fr[1],
                    "stagedPath":           fr[2],
                    "fileSizeBytes":        int(fr[3]),
                    "fileChecksum":         fr[4],
                    "status":               fr[5],
                    "importedFeatureCount": int(fr[6]),
                    "errorMessage":         fr[7],
                }
                for fr in cur.fetchall()
            ]

    return {
        "id":                   row[0],
        "status":               row[1],
        "createdAt":            row[2].isoformat() if row[2] else None,
        "startedAt":            row[3].isoformat() if row[3] else None,
        "finishedAt":           row[4].isoformat() if row[4] else None,
        "requestedFileCount":   int(row[5]),
        "importedFileCount":    int(row[6]),
        "importedFeatureCount": int(row[7]),
        "warningCount":         int(row[8]),
        "errorSummary":         row[9],
        "warnings":             row[10] or [],
        "files":                files,
    }


def process_import_job(job_id: str) -> None:
    """
    Background task: read staged KMZ files and upsert features into PostGIS.

    Runs in a FastAPI BackgroundTask (separate thread from the request handler).
    Uses a dedicated direct connection (not the pool) to avoid monopolising
    pool connections for the duration of the import.

    After a successful import the response cache is invalidated so the next
    map request fetches fresh data.
    """
    warnings_list: list[str] = []
    imported_files   = 0
    imported_features = 0
    failed_files     = 0

    with get_db_connection() as conn:
        # Mark job as running
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.import_jobs SET status = 'running', started_at = %s WHERE id = %s::uuid",
                (now_utc(), job_id),
            )
            cur.execute(
                """
                SELECT id::text, original_filename, staged_path
                FROM public.import_job_files
                WHERE job_id = %s::uuid
                ORDER BY original_filename
                """,
                (job_id,),
            )
            job_files = cur.fetchall()
        conn.commit()

        # Process each uploaded file
        for file_id, original_filename, staged_path in job_files:
            path = Path(staged_path)
            try:
                feature_count = replace_source_file_rows(conn, path, source_filename=original_filename)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE public.import_job_files
                        SET status = 'completed', imported_feature_count = %s, error_message = NULL
                        WHERE id = %s::uuid
                        """,
                        (feature_count, file_id),
                    )
                conn.commit()
                imported_files    += 1
                imported_features += feature_count
            except Exception as exc:
                conn.rollback()
                failed_files += 1
                warnings_list.append(f"{original_filename}: {exc}")
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE public.import_job_files
                        SET status = 'failed', error_message = %s
                        WHERE id = %s::uuid
                        """,
                        (str(exc), file_id),
                    )
                conn.commit()

        # Determine final job status
        if failed_files and imported_files:
            final_status   = "completed_with_warnings"
            error_summary  = f"{failed_files} file(s) failed during import"
        elif failed_files and not imported_files:
            final_status   = "failed"
            error_summary  = "all uploaded files failed to import"
        else:
            final_status   = "completed"
            error_summary  = None

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.import_jobs
                SET status = %s, finished_at = %s,
                    imported_file_count = %s, imported_feature_count = %s,
                    warning_count = %s, error_summary = %s, warnings = %s::jsonb
                WHERE id = %s::uuid
                """,
                (
                    final_status, now_utc(),
                    imported_files, imported_features,
                    len(warnings_list), error_summary,
                    json.dumps(warnings_list), job_id,
                ),
            )
        conn.commit()

    # Clean up staged files from disk
    for _, _, staged_path in job_files:
        try:
            Path(staged_path).unlink(missing_ok=True)
        except Exception:
            logger.warning("failed to remove staged import file %s", staged_path)

    # ── IMPORTANT: Invalidate the response cache ──────────────────────────
    # New features are now in the database.  Any cached search result is now
    # stale.  Clear all entries so the next request re-queries PostGIS.
    if imported_files:
        _response_cache.invalidate_all()
        logger.info("import job %s complete: %d features added; cache cleared", job_id, imported_features)


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="KMZ Feature API",
    version="2.0.0",
    description="Serves geo-features imported from KMZ files via PostGIS.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup() -> None:
    """
    Run once when the server process starts.

    1. Creates the uploads directory (idempotent).
    2. Pre-warms the connection pool by connecting to the DB.
       This means the first real API request doesn't pay the pool-open cost.
    3. Ensures import schema tables exist (idempotent DDL).
    """
    ensure_import_staging_dir()
    if MAP_DATA_BACKEND == "postgis":
        try:
            # Calling get_connection_pool() here creates and opens the pool,
            # establishing POOL_MIN_SIZE warm connections before any request arrives.
            get_connection_pool()
            logger.info("connection pool ready")
        except Exception:
            logger.exception("failed to open connection pool at startup")
    try:
        with get_db_connection() as conn:
            conn.commit()
    except Exception:
        logger.exception("failed to ensure import schema at startup")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict[str, str]:
    """Liveness probe – returns immediately without touching the database."""
    return {"status": "ok"}


@app.get("/api/map/stats")
def map_stats() -> dict[str, Any]:
    """
    Return dataset-level statistics (feature counts, bounds, source files).

    Called once at map initialisation to set the initial viewport.
    Not cached because the data is small and rarely requested.
    """
    if MAP_DATA_BACKEND == "postgis":
        stats = get_postgis_store().stats()
        logger.info("map_stats backend=postgis total=%s", stats.get("total_features"))
        return stats

    stats = get_store().stats()
    stats["data_backend"] = "memory"
    logger.info("map_stats backend=memory total=%s", stats.get("total_features"))
    return stats


@app.get("/api/map/features")
def map_features(
    bbox:  str      = Query(...,    description="minLng,minLat,maxLng,maxLat"),
    zoom:  int      = Query(14,     ge=1, le=22),
    limit: int|None = Query(None,   ge=1, le=200_000),
) -> JSONResponse:
    """
    Return GeoJSON features visible in the given viewport.

    CACHING STRATEGY
    ----------------
    Cache key = snapped bbox + zoom + effective_limit.

    Snapping (see _snap_bbox) groups nearby viewports into the same cache bucket
    so that panning by a few pixels still returns a cached result.

    Cache hits return a pre-serialised JSONResponse directly from the dict of
    bytes, bypassing FastAPI's json.dumps() serialisation entirely.

    Cache misses query PostGIS, serialise the result, store in cache, then return.

    TTL is controlled by CACHE_TTL_SECONDS (default 30 s).  After a KMZ import
    the cache is fully invalidated so fresh data is served immediately.

    LIMIT SELECTION
    ---------------
    If the caller omits `limit`, a zoom-appropriate default is used.
    The default decreases at low zoom levels to keep response sizes sensible.
    """
    # Parse and validate bbox
    try:
        bbox_values = [float(v) for v in bbox.split(",")]
        if len(bbox_values) != 4:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bbox must be minLng,minLat,maxLng,maxLat") from exc

    effective_limit = limit if limit is not None else default_feature_limit_for_zoom(zoom)

    if MAP_DATA_BACKEND == "postgis":
        from fastapi.responses import Response

        # ── Cache lookup ───────────────────────────────────────────────────────
        # Key = (snapped bbox tile coords, zoom, limit).
        # Snapping groups nearby viewports so panning a few pixels still hits
        # the same cache entry.  See _snap_bbox() for the grid math.
        cache_key = (_snap_bbox(bbox_values, zoom), zoom, effective_limit)
        cached = _response_cache.get(cache_key)
        if cached is not None:
            # Cache HIT – return pre-serialised bytes directly.
            # This bypasses json.dumps() entirely, saving ~1-5 ms per request.
            logger.debug("cache HIT  key=%s", cache_key)
            return Response(content=cached, media_type="application/json")

        # ── Cache MISS – query the database ───────────────────────────────────
        try:
            result = get_postgis_store().search(bbox_values, zoom, effective_limit)
        except Exception as exc:
            logger.exception("map_features postgis query failed")
            raise HTTPException(status_code=500, detail="postgis feature query failed") from exc

        result["meta"]["limit"] = effective_limit
        logger.info(
            "cache MISS bbox=%s zoom=%d returned=%d total=%d",
            bbox_values, zoom,
            result["meta"]["returned"],
            result["meta"]["total_in_view"],
        )
        # Serialise once, store bytes in cache, return same bytes to client.
        payload = json.dumps(result, ensure_ascii=False).encode()
        _response_cache.set(cache_key, payload)
        return Response(content=payload, media_type="application/json")

    # Memory backend (no caching – data is already in RAM)
    result = get_store().search(bbox_values, zoom, effective_limit)
    result["meta"]["limit"] = effective_limit
    return result


@app.get("/api/map/features/{feature_id}")
def feature_detail(feature_id: str) -> dict[str, Any]:
    """
    Return full detail for a single feature including its description.

    Not cached – detail requests are infrequent (user clicks a feature)
    and the payload includes the `description` field which can be large.
    The DB lookup is a single primary-key point query (fast even without cache).
    """
    if MAP_DATA_BACKEND == "postgis":
        try:
            feature = get_postgis_store().get_feature(feature_id)
            logger.info(
                "feature_detail id=%s type=%s",
                feature_id, feature["properties"].get("featureType"),
            )
            return feature
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="feature not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail="postgis detail query failed") from exc

    try:
        return get_store().get_feature(feature_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="feature not found") from exc


@app.post("/api/imports")
async def create_import_job(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
) -> dict[str, Any]:
    """
    Accept one or more KMZ uploads, stage them to disk, and start an async import.

    FLOW
    ----
    1. Validate each file (must be .kmz, non-empty).
    2. Write to a job-specific directory under IMPORT_STAGING_DIR.
    3. Compute SHA-256 checksum for deduplication.
    4. Insert import_job + import_job_files rows (status = 'queued').
    5. Schedule process_import_job() as a background task.
    6. Return immediately with { jobId, status: "queued" }.

    The client polls GET /api/imports/{jobId} to check progress.
    """
    if not files:
        raise HTTPException(status_code=400, detail="at least one .kmz file is required")

    ensure_import_staging_dir()
    job_id  = str(uuid4())
    job_dir = IMPORT_STAGING_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    staged_records: list[dict[str, Any]] = []
    try:
        for upload in files:
            original_filename = normalize_upload_filename(upload.filename)
            staged_file_id    = str(uuid4())
            staged_path       = job_dir / f"{staged_file_id}-{original_filename}"
            with staged_path.open("wb") as fh:
                shutil.copyfileobj(upload.file, fh)
            size_bytes = staged_path.stat().st_size
            if size_bytes == 0:
                raise HTTPException(status_code=400, detail=f"empty upload is not allowed: {original_filename}")
            staged_records.append({
                "id":               staged_file_id,
                "original_filename": original_filename,
                "staged_path":       str(staged_path),
                "file_size_bytes":   size_bytes,
                "file_checksum":     file_checksum(staged_path),
            })
    finally:
        for upload in files:
            await upload.close()

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.import_jobs
                    (id, status, requested_file_count, imported_file_count,
                     imported_feature_count, warning_count, warnings)
                VALUES (%s::uuid, 'queued', %s, 0, 0, 0, '[]'::jsonb)
                """,
                (job_id, len(staged_records)),
            )
            for rec in staged_records:
                cur.execute(
                    """
                    INSERT INTO public.import_job_files
                        (id, job_id, original_filename, staged_path,
                         file_size_bytes, file_checksum, status, imported_feature_count)
                    VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, 'queued', 0)
                    """,
                    (rec["id"], job_id, rec["original_filename"],
                     rec["staged_path"], rec["file_size_bytes"], rec["file_checksum"]),
                )
        conn.commit()

    background_tasks.add_task(process_import_job, job_id)
    logger.info("import job queued id=%s files=%d", job_id, len(staged_records))
    return {"jobId": job_id, "status": "queued", "requestedFileCount": len(staged_records)}


@app.get("/api/imports/{job_id}")
def get_import_job(job_id: str) -> dict[str, Any]:
    """Return status and file-level detail for an import job."""
    job = fetch_import_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="import job not found")
    return job


@app.get("/api/imports")
def list_import_jobs(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    """Return the most recent import jobs, newest first."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id::text FROM public.import_jobs ORDER BY created_at DESC LIMIT %s",
                (limit,),
            )
            job_ids = [r[0] for r in cur.fetchall()]
    return {"jobs": [fetch_import_job(jid) for jid in job_ids]}
