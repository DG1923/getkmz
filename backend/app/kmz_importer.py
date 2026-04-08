from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import geopandas as gpd
import psycopg

LAYER_NAMES: list[tuple[str, str]] = [
    ("Point Features", "point"),
    ("Line Features", "line"),
    ("Area Features", "polygon"),
]

TILE_VIEW_SQL = """
CREATE OR REPLACE VIEW public.kmz_features_tiles AS
SELECT
    id,
    feature_type,
    NULLIF(BTRIM(properties ->> 'Name'), '') AS label_text,
    name,
    source_file,
    geom
FROM public.kmz_features;
"""

IMPORT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS public.import_jobs (
    id uuid PRIMARY KEY,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    started_at timestamptz NULL,
    finished_at timestamptz NULL,
    requested_file_count integer NOT NULL DEFAULT 0,
    imported_file_count integer NOT NULL DEFAULT 0,
    imported_feature_count integer NOT NULL DEFAULT 0,
    warning_count integer NOT NULL DEFAULT 0,
    error_summary text NULL,
    warnings jsonb NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS public.import_job_files (
    id uuid PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES public.import_jobs(id) ON DELETE CASCADE,
    original_filename text NOT NULL,
    staged_path text NOT NULL,
    file_size_bytes bigint NOT NULL,
    file_checksum text NOT NULL,
    status text NOT NULL,
    imported_feature_count integer NOT NULL DEFAULT 0,
    error_message text NULL
);
"""

UPSERT_FEATURE_SQL = """
    INSERT INTO public.kmz_features (id, feature_type, name, description, source_file, properties, geom)
    VALUES (%s, %s, %s, %s, %s, %s::jsonb, ST_Force2D(ST_GeomFromWKB(decode(%s, 'hex'), 4326)))
    ON CONFLICT (id) DO UPDATE SET
        feature_type = EXCLUDED.feature_type,
        name = EXCLUDED.name,
        description = EXCLUDED.description,
        source_file = EXCLUDED.source_file,
        properties = EXCLUDED.properties,
        geom = EXCLUDED.geom
"""


def ensure_import_schema(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        cur.execute(IMPORT_SCHEMA_SQL)
        cur.execute(TILE_VIEW_SQL)


def to_json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    try:
        if gpd.pd.isna(value):
            return None
    except Exception:
        pass
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, (str, int, bool)):
        return value
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return str(value)
    return str(value)


def build_rows_from_kmz(kmz_path: Path, source_filename: str | None = None) -> list[tuple[str, str, str | None, str | None, str, str, str]]:
    logical_filename = source_filename or kmz_path.name
    logical_stem = Path(logical_filename).stem
    rows: list[tuple[str, str, str | None, str | None, str, str, str]] = []

    for layer_name, feature_type in LAYER_NAMES:
        layer = gpd.read_file(kmz_path, layer=layer_name, driver="KML")
        if layer.empty:
            continue

        layer = layer.to_crs(4326)
        for idx, row in layer.iterrows():
            geom = row.geometry
            if geom is None:
                continue

            feature_id = f"{logical_stem}-{feature_type}-{idx}"
            name = to_json_value(row.get("Name"))
            if not name:
                name = f"{feature_type.title()} {idx}"
            description = to_json_value(row.get("description"))
            properties = {
                key: to_json_value(value)
                for key, value in row.items()
                if key != "geometry"
            }
            properties["layer_name"] = layer_name
            properties["feature_type"] = feature_type
            properties["source_file"] = logical_filename
            rows.append(
                (
                    feature_id,
                    feature_type,
                    None if name is None else str(name),
                    None if description is None else str(description),
                    logical_filename,
                    json.dumps(properties, ensure_ascii=False),
                    geom.wkb_hex,
                )
            )

    return rows


def replace_source_file_rows(
    conn: psycopg.Connection[Any],
    kmz_path: Path,
    source_filename: str,
) -> int:
    rows = build_rows_from_kmz(kmz_path, source_filename=source_filename)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM public.kmz_features WHERE source_file = %s", (source_filename,))
        if rows:
            cur.executemany(UPSERT_FEATURE_SQL, rows)
        cur.execute(TILE_VIEW_SQL)
    return len(rows)


def import_kmz_files(
    conn: psycopg.Connection[Any],
    kmz_files: list[Path],
    truncate: bool,
) -> tuple[int, int]:
    total_files = 0
    total_rows = 0
    with conn.cursor() as cur:
        if truncate:
            cur.execute("TRUNCATE TABLE public.kmz_features")

    for kmz_path in kmz_files:
        rows = build_rows_from_kmz(kmz_path, source_filename=kmz_path.name)
        if not rows:
            continue
        with conn.cursor() as cur:
            cur.executemany(UPSERT_FEATURE_SQL, rows)
        total_files += 1
        total_rows += len(rows)

    with conn.cursor() as cur:
        cur.execute(TILE_VIEW_SQL)

    return total_files, total_rows


def file_checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
