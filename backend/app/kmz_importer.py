"""
backend/app/kmz_importer.py
============================
Parses KMZ files and upserts their features into the PostGIS database.

WHAT IS A KMZ FILE?
-------------------
A KMZ file is a zipped KML (Keyhole Markup Language) file.  KML is an XML
dialect originally developed for Google Earth.  GeoPandas reads it via the
GDAL/OGR driver "KML", which extracts named layers like "Point Features",
"Line Features", and "Area Features".

IMPORT FLOW
-----------
KMZ file on disk
  → build_rows_from_kmz()          parse with GeoPandas, normalise values
      → list of row tuples
  → replace_source_file_rows()     DELETE old rows, executemany UPSERT
      → PostGIS table kmz_features

UPSERT STRATEGY
---------------
We use INSERT … ON CONFLICT (id) DO UPDATE rather than a plain INSERT.
This makes re-importing the same KMZ file idempotent: existing features are
updated in place, new ones are added, and deleted features are removed by the
preceding DELETE … WHERE source_file = %s.

BBOX PRE-COMPUTATION
--------------------
Every row stores a pre-computed float8[4] bounding box column alongside the
geometry.  This means search queries never need to call Box2D(geom) at query
time – a significant disk I/O saving when returning hundreds of features.

The SQL CTE trick:
    WITH parsed AS (SELECT ST_Force2D(ST_GeomFromWKB(...)) AS g)
    INSERT … SELECT …, ARRAY[ST_XMin(Box2D(g)), …] FROM parsed
ensures the geometry WKB hex string is parsed only ONCE by PostgreSQL, even
though we need it both for the geom column and the four bbox coordinates.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import geopandas as gpd
import psycopg

# ---------------------------------------------------------------------------
# Layer mapping – KMZ layer name → feature_type string stored in DB
# ---------------------------------------------------------------------------

LAYER_NAMES: list[tuple[str, str]] = [
    ("Point Features", "point"),
    ("Line Features",  "line"),
    ("Area Features",  "polygon"),
]

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

TILE_VIEW_SQL = """
DROP VIEW IF EXISTS public.kmz_features_tiles;
CREATE VIEW public.kmz_features_tiles AS
SELECT
    id,
    feature_type,
    -- Extract the Name property directly from the jsonb column and clean it.
    -- NULLIF converts empty string to NULL so the map renderer hides the label.
    NULLIF(BTRIM(properties ->> 'Name'), '') AS label_text,
    name,
    source_file,
    geom
FROM public.kmz_features;
"""
# WHY DROP + CREATE instead of CREATE OR REPLACE?
# PostgreSQL's CREATE OR REPLACE VIEW cannot change the name or type of existing
# columns – only add new columns at the end.  DROP + CREATE is the safe pattern
# when the column list may have changed between deployments.

IMPORT_SCHEMA_SQL = """
-- Import job tracking tables.
-- IF NOT EXISTS makes these idempotent – safe to call on every startup.

CREATE TABLE IF NOT EXISTS public.import_jobs (
    id                     uuid        PRIMARY KEY,
    status                 text        NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT NOW(),
    started_at             timestamptz NULL,
    finished_at            timestamptz NULL,
    requested_file_count   integer     NOT NULL DEFAULT 0,
    imported_file_count    integer     NOT NULL DEFAULT 0,
    imported_feature_count integer     NOT NULL DEFAULT 0,
    warning_count          integer     NOT NULL DEFAULT 0,
    error_summary          text        NULL,
    warnings               jsonb       NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS public.import_job_files (
    id                     uuid        PRIMARY KEY,
    job_id                 uuid        NOT NULL REFERENCES public.import_jobs(id) ON DELETE CASCADE,
    original_filename      text        NOT NULL,
    staged_path            text        NOT NULL,   -- absolute path on the API server filesystem
    file_size_bytes        bigint      NOT NULL,
    file_checksum          text        NOT NULL,   -- SHA-256 hex, for deduplication
    status                 text        NOT NULL,
    imported_feature_count integer     NOT NULL DEFAULT 0,
    error_message          text        NULL
);
"""

UPSERT_FEATURE_SQL = """
    -- Parse the WKB hex once in a CTE so PostgreSQL doesn't repeat the decode
    -- work for each of the four bbox coordinate extractions below.
    WITH parsed AS (
        SELECT ST_Force2D(ST_GeomFromWKB(decode(%s, 'hex'), 4326)) AS g
        --      ↑ Strip Z/M coordinates (Force2D) because:
        --        1. KML often embeds altitude (Z) which is meaningless for 2D maps.
        --        2. The GIST index and ST_Intersects are faster on 2D geometry.
        --        3. ST_AsGeoJSON output is smaller without the Z coordinate.
    )
    INSERT INTO public.kmz_features (
        id, feature_type, name, description, source_file, properties, geom, bbox
    )
    SELECT
        %s,          -- id           (text primary key, e.g. "dc1-point-0")
        %s,          -- feature_type ("point" | "line" | "polygon")
        %s,          -- name         (display name, may be NULL)
        %s,          -- description  (HTML description from KML, may be NULL)
        %s,          -- source_file  (original KMZ filename)
        %s::jsonb,   -- properties   (all KML attributes as JSON object)
        g,           -- geom         (PostGIS geometry, EPSG:4326)
        -- Pre-compute the bounding box as a plain float array.
        -- Stored once at import time; eliminates Box2D(geom) calls at query time.
        ARRAY[
            ST_XMin(Box2D(g)),   -- minLng (west)
            ST_YMin(Box2D(g)),   -- minLat (south)
            ST_XMax(Box2D(g)),   -- maxLng (east)
            ST_YMax(Box2D(g))    -- maxLat (north)
        ]
    FROM parsed
    ON CONFLICT (id) DO UPDATE SET
        -- Re-import is idempotent: update every column except the primary key.
        feature_type = EXCLUDED.feature_type,
        name         = EXCLUDED.name,
        description  = EXCLUDED.description,
        source_file  = EXCLUDED.source_file,
        properties   = EXCLUDED.properties,
        geom         = EXCLUDED.geom,
        bbox         = EXCLUDED.bbox
"""
# Parameter order for executemany:
#   (wkb_hex, id, feature_type, name, description, source_file, properties_json)


# ---------------------------------------------------------------------------
# Schema bootstrap
# ---------------------------------------------------------------------------

def ensure_import_schema(conn: psycopg.Connection[Any]) -> None:
    """
    Create import tracking tables and the tile view if they don't exist yet.

    Called at startup and before every import.  All SQL is idempotent
    (IF NOT EXISTS / DROP IF EXISTS) so it is safe to call repeatedly.
    """
    with conn.cursor() as cur:
        cur.execute(IMPORT_SCHEMA_SQL)
        cur.execute(TILE_VIEW_SQL)


# ---------------------------------------------------------------------------
# Value normalisation
# ---------------------------------------------------------------------------

def to_json_value(value: Any) -> Any:
    """
    Convert any GeoPandas/NumPy attribute value to a JSON-serialisable type.

    WHY IS THIS NEEDED?
    GeoPandas reads KML attributes as mixed Python/NumPy types:
      • Strings → str  (safe)
      • Integers → numpy.int64  (not JSON-serialisable by default)
      • Floats → numpy.float64  (ditto, and may be NaN/Inf)
      • Missing → numpy.nan (float, not None)

    json.dumps() raises TypeError on numpy scalars and ValueError on NaN.
    This function normalises everything to plain Python primitives.

    DECISION TREE
    -------------
    None                → None
    list / dict         → return as-is  (already JSON-safe)
    numpy.nan/NaN float → None          (JSON has no NaN concept)
    float NaN or Inf    → None          (would cause json.dumps ValueError)
    str / int / bool    → return as-is
    numpy scalar        → .item()       (converts to Python int/float/str)
    anything else       → str(value)    (fallback – never raises)
    """
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    # numpy.nan is a float, but pd.isna() also catches None and NaT.
    # The try/except catches TypeError for types that don't support isna().
    try:
        if gpd.pd.isna(value):
            return None
    except Exception:
        pass
    if isinstance(value, float):
        # math.isnan / math.isinf handle Python floats; numpy floats too.
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, (str, int, bool)):
        return value
    # numpy scalar types (int64, float64, bool_) have an .item() method that
    # returns the equivalent plain Python scalar.
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return str(value)
    return str(value)


# ---------------------------------------------------------------------------
# KMZ parsing
# ---------------------------------------------------------------------------

# Type alias for a row tuple fed to UPSERT_FEATURE_SQL via executemany.
# Order must match the SQL parameter order:
#   (wkb_hex, id, feature_type, name, description, source_file, properties_json)
_RowTuple = tuple[str, str, str, str | None, str | None, str, str]


def build_rows_from_kmz(
    kmz_path: Path,
    source_filename: str | None = None,
) -> list[_RowTuple]:
    """
    Parse a KMZ file and return a list of DB row tuples ready for executemany.

    Parameters
    ----------
    kmz_path       : Absolute path to the .kmz file on disk.
    source_filename: The original user-facing filename (may differ from kmz_path.name
                     if the file was staged with a UUID prefix).

    Returns
    -------
    List of tuples: (wkb_hex, id, feature_type, name, description, source_file, properties_json)

    WHY iterrows() INSTEAD OF vectorised operations?
    Each row needs individual per-value normalisation (to_json_value) and the
    feature_id must encode the row index.  A row-by-row loop is clearer and
    correct; the bottleneck is disk I/O reading the KMZ, not the Python loop.

    WHY geom.wkb_hex?
    PostgreSQL's COPY/executemany doesn't accept Shapely objects directly.
    WKB (Well-Known Binary) hex is a compact, lossless geometry representation
    that psycopg passes as a plain string parameter.  decode(%s, 'hex') in the
    SQL converts it back to binary for ST_GeomFromWKB.
    """
    logical_filename = source_filename or kmz_path.name
    logical_stem     = Path(logical_filename).stem
    rows: list[_RowTuple] = []

    for layer_name, feature_type in LAYER_NAMES:
        # gpd.read_file() uses GDAL/OGR under the hood.
        # driver="KML" is required because GDAL auto-detection can misidentify
        # KMZ as a ZIP archive rather than a KML container.
        layer = gpd.read_file(kmz_path, layer=layer_name, driver="KML")
        if layer.empty:
            continue

        # Ensure coordinates are in EPSG:4326 (lon/lat degrees).
        # KML is always in WGS84 (EPSG:4326) by spec, but to_crs() is a
        # no-op if the CRS already matches, so this is a safe guard.
        layer = layer.to_crs(4326)

        for idx, row in layer.iterrows():
            geom = row.geometry
            if geom is None:
                continue   # skip features with no geometry

            # Build a stable, human-readable primary key.
            # Format: "{stem}-{type}-{index}"  e.g. "dc1-point-42"
            # The index is the GeoDataFrame row index (0-based per layer).
            feature_id = f"{logical_stem}-{feature_type}-{idx}"

            # Name: use the KML "Name" attribute; fall back to "{Type} {idx}".
            name = to_json_value(row.get("Name"))
            if not name:
                name = f"{feature_type.title()} {idx}"

            description = to_json_value(row.get("description"))

            # Collect ALL KML attributes into the properties jsonb column.
            # This preserves arbitrary metadata without requiring schema changes.
            properties: dict[str, Any] = {
                key: to_json_value(value)
                for key, value in row.items()
                if key != "geometry"   # geometry lives in its own column
            }
            # Inject a few derived fields so the frontend can filter/group
            # without re-parsing the KMZ.
            properties["layer_name"]   = layer_name
            properties["feature_type"] = feature_type
            properties["source_file"]  = logical_filename

            rows.append((
                geom.wkb_hex,                                           # parsed once by DB CTE
                feature_id,                                             # id
                feature_type,                                           # feature_type
                None if name is None else str(name),                    # name
                None if description is None else str(description),      # description
                logical_filename,                                       # source_file
                json.dumps(properties, ensure_ascii=False),             # properties
            ))

    return rows


# ---------------------------------------------------------------------------
# Database write operations
# ---------------------------------------------------------------------------

def replace_source_file_rows(
    conn: psycopg.Connection[Any],
    kmz_path: Path,
    source_filename: str,
) -> int:
    """
    Atomically replace all features from one source KMZ file.

    Strategy:
      1. DELETE all existing rows WHERE source_file = source_filename.
         This handles features that were present in the old version but have
         been removed from the new version (pure upsert would leave them).
      2. executemany(UPSERT_FEATURE_SQL, rows) – batch insert all new rows.
      3. Recreate the tile view (DROP + CREATE) so pg_tileserv sees fresh data.

    The caller (process_import_job) manages the transaction: it calls
    conn.commit() on success and conn.rollback() on exception so that a
    partial import doesn't corrupt the table.

    Returns the number of features imported.

    WHY executemany AND NOT COPY?
    psycopg's executemany sends each row as a parameterised statement.
    For KMZ files with a few thousand features this is fast enough.
    For very large datasets (> 100k features) consider using
    psycopg.copy() with a COPY FROM STDIN … WITH (FORMAT binary) approach.
    """
    rows = build_rows_from_kmz(kmz_path, source_filename=source_filename)
    with conn.cursor() as cur:
        # Step 1: Remove stale rows for this source file.
        cur.execute(
            "DELETE FROM public.kmz_features WHERE source_file = %s",
            (source_filename,),
        )
        # Step 2: Batch-insert all new rows.
        if rows:
            cur.executemany(UPSERT_FEATURE_SQL, rows)
        # Step 3: Rebuild tile view so pg_tileserv reflects the new data.
        cur.execute(TILE_VIEW_SQL)
    return len(rows)


def import_kmz_files(
    conn: psycopg.Connection[Any],
    kmz_files: list[Path],
    truncate: bool,
) -> tuple[int, int]:
    """
    Bulk-import a list of KMZ files.

    Used by the CLI script (scripts/import_kmz_to_postgis.py).
    Not used by the API import flow (which uses replace_source_file_rows per file).

    Parameters
    ----------
    conn     : Open database connection (caller manages transaction).
    kmz_files: List of KMZ file paths to import.
    truncate : If True, TRUNCATE the table before importing (full reload).
               If False, UPSERT only (incremental update).

    Returns (total_files_imported, total_features_imported).
    """
    total_files = 0
    total_rows  = 0
    with conn.cursor() as cur:
        if truncate:
            # TRUNCATE is faster than DELETE for full reloads because it
            # doesn't write individual row deletions to the WAL log.
            cur.execute("TRUNCATE TABLE public.kmz_features")

    for kmz_path in kmz_files:
        rows = build_rows_from_kmz(kmz_path, source_filename=kmz_path.name)
        if not rows:
            continue
        with conn.cursor() as cur:
            cur.executemany(UPSERT_FEATURE_SQL, rows)
        total_files += 1
        total_rows  += len(rows)

    with conn.cursor() as cur:
        cur.execute(TILE_VIEW_SQL)

    return total_files, total_rows


# ---------------------------------------------------------------------------
# File utilities
# ---------------------------------------------------------------------------

def file_checksum(path: Path) -> str:
    """
    Compute the SHA-256 hex digest of a file.

    Read in 1 MB chunks to avoid loading large KMZ files entirely into RAM.
    The checksum is stored in import_job_files.file_checksum and can be used
    to detect duplicate uploads before wasting time on a redundant import.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
