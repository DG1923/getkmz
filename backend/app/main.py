from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
from typing import Any

import geopandas as gpd
import psycopg
from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from shapely.geometry import box, mapping
from shapely.geometry.base import BaseGeometry

try:
    from .kmz_importer import ensure_import_schema, file_checksum, replace_source_file_rows
except ImportError:
    from app.kmz_importer import ensure_import_schema, file_checksum, replace_source_file_rows

BASE_DIR = Path(__file__).resolve().parents[1]
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://gis:gis@localhost:5432/gis?connect_timeout=5")
MAP_DATA_BACKEND = os.getenv("MAP_DATA_BACKEND", "postgis").lower()
IMPORT_STAGING_DIR = Path(os.getenv("IMPORT_STAGING_DIR", str(BASE_DIR / "uploads")))
LAYER_NAMES = [
    ("Point Features", "point"),
    ("Line Features", "line"),
    ("Area Features", "polygon"),
]
logger = logging.getLogger("kmz_api")


def geometry_tolerance_for_zoom(zoom: int) -> float:
    if zoom <= 11:
        return 0.00008
    if zoom <= 13:
        return 0.00003
    if zoom <= 15:
        return 0.00001
    return 0.0


def default_feature_limit_for_zoom(zoom: int) -> int:
    if zoom <= 10:
        return 200
    if zoom <= 12:
        return 350
    if zoom <= 14:
        return 600
    if zoom <= 16:
        return 1200
    return 2000


def normalize_label_text(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if gpd.pd.isna(value):
            return None
    except Exception:
        pass
    label = str(value).strip()
    if not label:
        return None
    return label


class FeatureStore:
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
                layer["source_file"] = kmz_path.name
                layer["feature_type"] = feature_type
                layer["feature_id"] = [f"{kmz_path.stem}-{feature_type}-{i}" for i in range(len(layer))]
                layer["display_name"] = layer["Name"].fillna(feature_type.title())
                frames.append(layer)

        if not frames:
            sources = ", ".join(str(path.name) for path in self.kmz_paths)
            raise RuntimeError(f"No layers found in discovered KMZ files: {sources}")

        merged = gpd.GeoDataFrame(
            gpd.pd.concat(frames, ignore_index=True),
            geometry="geometry",
            crs="EPSG:4326",
        )
        merged["bbox"] = merged.geometry.bounds.apply(
            lambda row: [row["minx"], row["miny"], row["maxx"], row["maxy"]], axis=1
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
            filtered["geometry"] = filtered.geometry.apply(
                lambda geom: geom if geom.geom_type == "Point" else geom.simplify(tolerance, preserve_topology=True)
            )

        feature_types_in_view = sorted(filtered["feature_type"].dropna().unique().tolist())
        if feature_types_in_view:
            per_type = max(1, limit // len(feature_types_in_view))
            selected_chunks: list[gpd.GeoDataFrame] = []

            for feature_type in feature_types_in_view:
                group = filtered[filtered["feature_type"] == feature_type].sort_values(["display_name"])
                selected_chunks.append(group.head(per_type))

            selected = gpd.pd.concat(selected_chunks, ignore_index=False)
            remaining_slots = limit - len(selected)
            if remaining_slots > 0:
                leftovers = filtered.drop(selected.index, errors="ignore").sort_values(["display_name"]).head(remaining_slots)
                selected = gpd.pd.concat([selected, leftovers], ignore_index=False)
            filtered = selected.head(limit).copy()
        else:
            filtered = filtered.head(limit).copy()

        filtered["draw_priority"] = filtered["feature_type"].map({"polygon": 0, "line": 1, "point": 2})
        filtered = filtered.sort_values(["draw_priority", "display_name"])

        features = [self._to_feature(row) for _, row in filtered.iterrows()]
        returned_by_type = filtered["feature_type"].value_counts().to_dict()
        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": {
                "returned": len(features),
                "total_in_view": int(self.gdf.geometry.intersects(viewport).sum()),
                "returned_by_type": returned_by_type,
                "total_by_type": self.gdf[self.gdf.geometry.intersects(viewport)]["feature_type"].value_counts().to_dict(),
                "zoom": zoom,
                "bbox": bbox_values,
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
        files = sorted({str(path.name) for path in self.kmz_paths})
        return {
            "source_files": files,
            "total_features": int(len(self.gdf)),
            "counts_by_type": counts,
            "bounds": bounds,
        }

    def _to_feature(self, row: Any, include_description: bool = False) -> dict[str, Any]:
        excluded_columns = {
            "geometry",
            "feature_id",
            "display_name",
            "feature_type",
            "source_file",
            "bbox",
            "draw_priority",
        }
        attributes = {
            str(column): self._to_json_value(row[column])
            for column in row.index
            if column not in excluded_columns
        }
        properties = {
            "id": row["feature_id"],
            "name": row["display_name"],
            "labelText": normalize_label_text(row.get("Name")),
            "featureType": row["feature_type"],
            "sourceFile": row["source_file"],
            "bbox": row["bbox"],
            "attributes": attributes,
        }
        if include_description:
            properties["description"] = self._to_json_value(row.get("description"))
        return {
            "type": "Feature",
            "geometry": mapping(row.geometry),
            "properties": properties,
        }

    @staticmethod
    def _to_json_value(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, dict)):
            return value
        try:
            if gpd.pd.isna(value):
                return None
        except Exception:
            pass
        if hasattr(value, "item"):
            try:
                return value.item()
            except Exception:
                return str(value)
        return str(value)


class PostGISFeatureStore:
    def __init__(self, database_url: str):
        self.database_url = database_url

    def search(self, bbox_values: list[float], zoom: int, limit: int) -> dict[str, Any]:
        min_lng, min_lat, max_lng, max_lat = bbox_values
        tolerance = geometry_tolerance_for_zoom(zoom)

        with psycopg.connect(self.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH viewport AS (
                        SELECT ST_MakeEnvelope(%s, %s, %s, %s, 4326) AS geom
                    ),
                    matched AS (
                        SELECT f.feature_type
                        FROM public.kmz_features AS f, viewport
                        WHERE f.geom && viewport.geom
                          AND ST_Intersects(f.geom, viewport.geom)
                    )
                    SELECT feature_type, COUNT(*)
                    FROM matched
                    GROUP BY feature_type
                    ORDER BY feature_type
                    """,
                    (min_lng, min_lat, max_lng, max_lat),
                )
                total_by_type = {feature_type: int(count) for feature_type, count in cur.fetchall()}
                total_in_view = sum(total_by_type.values())

                cur.execute(
                    """
                    WITH viewport AS (
                        SELECT ST_MakeEnvelope(%s, %s, %s, %s, 4326) AS geom
                    ),
                    matched AS (
                        SELECT
                            id,
                            feature_type,
                            name,
                            description,
                            source_file,
                            properties,
                            f.geom,
                            CASE
                                WHEN %s > 0
                                 AND GeometryType(f.geom) NOT IN ('POINT', 'MULTIPOINT')
                                THEN ST_SimplifyPreserveTopology(f.geom, %s)
                                ELSE f.geom
                            END AS display_geom
                        FROM public.kmz_features AS f, viewport
                        WHERE f.geom && viewport.geom
                          AND ST_Intersects(f.geom, viewport.geom)
                    ),
                    ranked AS (
                        SELECT
                            matched.*,
                            ROW_NUMBER() OVER (
                                PARTITION BY feature_type
                                ORDER BY COALESCE(name, feature_type), id
                            ) AS type_rank,
                            type_summary.type_count
                        FROM matched
                        CROSS JOIN (
                            SELECT COUNT(*) AS type_count
                            FROM (
                                SELECT DISTINCT feature_type
                                FROM matched
                            ) AS distinct_types
                        ) AS type_summary
                    ),
                    selected AS (
                        SELECT *
                        FROM ranked
                        WHERE type_rank <= CEIL(%s::numeric / GREATEST(type_count, 1))
                        ORDER BY
                            type_rank,
                            CASE feature_type
                                WHEN 'polygon' THEN 0
                                WHEN 'line' THEN 1
                                WHEN 'point' THEN 2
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
                        description,
                        source_file,
                        properties,
                        ST_AsGeoJSON(display_geom),
                        ARRAY[
                            ST_XMin(Box2D(geom)),
                            ST_YMin(Box2D(geom)),
                            ST_XMax(Box2D(geom)),
                            ST_YMax(Box2D(geom))
                        ] AS bbox
                    FROM selected
                    """,
                    (min_lng, min_lat, max_lng, max_lat, tolerance, tolerance, limit, limit),
                )
                rows = cur.fetchall()

        features = [self._row_to_feature(row, include_description=False) for row in rows]
        returned_by_type: dict[str, int] = {}
        for feature in features:
            feature_type = feature["properties"]["featureType"]
            returned_by_type[feature_type] = returned_by_type.get(feature_type, 0) + 1

        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": {
                "returned": len(features),
                "total_in_view": total_in_view,
                "returned_by_type": returned_by_type,
                "total_by_type": total_by_type,
                "zoom": zoom,
                "bbox": bbox_values,
                "simplify_tolerance": tolerance,
            },
        }

    def stats(self) -> dict[str, Any]:
        with psycopg.connect(self.database_url) as conn:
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
                counts_by_type = {feature_type: int(count) for feature_type, count in cur.fetchall()}

                cur.execute(
                    """
                    SELECT ARRAY_AGG(DISTINCT source_file ORDER BY source_file)
                    FROM public.kmz_features
                    """
                )
                source_files = cur.fetchone()[0] or []

                cur.execute(
                    """
                    SELECT
                        ST_XMin(extent_geom),
                        ST_YMin(extent_geom),
                        ST_XMax(extent_geom),
                        ST_YMax(extent_geom)
                    FROM (
                        SELECT ST_Extent(geom)::geometry AS extent_geom
                        FROM public.kmz_features
                    ) AS extent_data
                    """
                )
                bounds_row = cur.fetchone()

        if not bounds_row or bounds_row[0] is None:
            bounds = [0.0, 0.0, 0.0, 0.0]
        else:
            bounds = [float(bounds_row[0]), float(bounds_row[1]), float(bounds_row[2]), float(bounds_row[3])]

        return {
            "source_files": source_files,
            "total_features": total_features,
            "counts_by_type": counts_by_type,
            "bounds": bounds,
            "data_backend": "postgis",
        }

    def get_feature(self, feature_id: str) -> dict[str, Any]:
        with psycopg.connect(self.database_url) as conn:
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
                        ST_AsGeoJSON(geom),
                        ARRAY[
                            ST_XMin(geom),
                            ST_YMin(geom),
                            ST_XMax(geom),
                            ST_YMax(geom)
                        ] AS bbox
                    FROM public.kmz_features
                    WHERE id = %s
                    """,
                    (feature_id,),
                )
                row = cur.fetchone()

        if not row:
            raise KeyError(feature_id)

        return self._row_to_feature(row, include_description=True)

    @staticmethod
    def _row_to_feature(row: Any, include_description: bool) -> dict[str, Any]:
        (
            row_id,
            feature_type,
            name,
            description,
            source_file,
            attributes_source,
            geometry_json,
            bbox,
        ) = row
        attributes = dict(attributes_source or {})
        attributes.pop("geometry", None)
        label_text = normalize_label_text(attributes.get("Name"))
        properties_payload = {
            "id": row_id,
            "name": name or feature_type.title(),
            "labelText": label_text,
            "featureType": feature_type,
            "sourceFile": source_file,
            "bbox": [float(value) for value in bbox],
            "attributes": attributes,
        }
        if include_description:
            properties_payload["description"] = description
        return {
            "type": "Feature",
            "geometry": json.loads(geometry_json),
            "properties": properties_payload,
        }




@lru_cache
def get_postgis_store() -> PostGISFeatureStore:
    return PostGISFeatureStore(DATABASE_URL)


@lru_cache
def get_store() -> FeatureStore:
    kmz_paths = sorted((BASE_DIR / "data").glob("*.kmz"))
    if not kmz_paths:
        raise RuntimeError(f"No .kmz files found in {BASE_DIR / 'data'}")
    return FeatureStore(kmz_paths)


def get_db_connection() -> psycopg.Connection[Any]:
    conn = psycopg.connect(DATABASE_URL)
    ensure_import_schema(conn)
    return conn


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


def fetch_import_job(job_id: str) -> dict[str, Any] | None:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id::text,
                    status,
                    created_at,
                    started_at,
                    finished_at,
                    requested_file_count,
                    imported_file_count,
                    imported_feature_count,
                    warning_count,
                    error_summary,
                    warnings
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
                    id::text,
                    original_filename,
                    staged_path,
                    file_size_bytes,
                    file_checksum,
                    status,
                    imported_feature_count,
                    error_message
                FROM public.import_job_files
                WHERE job_id = %s::uuid
                ORDER BY original_filename
                """,
                (job_id,),
            )
            files = [
                {
                    "id": file_row[0],
                    "originalFilename": file_row[1],
                    "stagedPath": file_row[2],
                    "fileSizeBytes": int(file_row[3]),
                    "fileChecksum": file_row[4],
                    "status": file_row[5],
                    "importedFeatureCount": int(file_row[6]),
                    "errorMessage": file_row[7],
                }
                for file_row in cur.fetchall()
            ]

    return {
        "id": row[0],
        "status": row[1],
        "createdAt": row[2].isoformat() if row[2] else None,
        "startedAt": row[3].isoformat() if row[3] else None,
        "finishedAt": row[4].isoformat() if row[4] else None,
        "requestedFileCount": int(row[5]),
        "importedFileCount": int(row[6]),
        "importedFeatureCount": int(row[7]),
        "warningCount": int(row[8]),
        "errorSummary": row[9],
        "warnings": row[10] or [],
        "files": files,
    }


def process_import_job(job_id: str) -> None:
    warnings: list[str] = []
    imported_files = 0
    imported_features = 0
    failed_files = 0

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.import_jobs
                SET status = 'running', started_at = %s
                WHERE id = %s::uuid
                """,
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

        for file_id, original_filename, staged_path in job_files:
            path = Path(staged_path)
            try:
                feature_count = replace_source_file_rows(conn, path, source_filename=original_filename)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE public.import_job_files
                        SET status = 'completed',
                            imported_feature_count = %s,
                            error_message = NULL
                        WHERE id = %s::uuid
                        """,
                        (feature_count, file_id),
                    )
                conn.commit()
                imported_files += 1
                imported_features += feature_count
            except Exception as exc:
                conn.rollback()
                failed_files += 1
                warnings.append(f"{original_filename}: {exc}")
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE public.import_job_files
                        SET status = 'failed',
                            error_message = %s
                        WHERE id = %s::uuid
                        """,
                        (str(exc), file_id),
                    )
                conn.commit()

        final_status = "completed"
        error_summary = None
        if failed_files and imported_files:
            final_status = "completed_with_warnings"
            error_summary = f"{failed_files} file(s) failed during import"
        elif failed_files and not imported_files:
            final_status = "failed"
            error_summary = "all uploaded files failed to import"

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.import_jobs
                SET status = %s,
                    finished_at = %s,
                    imported_file_count = %s,
                    imported_feature_count = %s,
                    warning_count = %s,
                    error_summary = %s,
                    warnings = %s::jsonb
                WHERE id = %s::uuid
                """,
                (
                    final_status,
                    now_utc(),
                    imported_files,
                    imported_features,
                    len(warnings),
                    error_summary,
                    json.dumps(warnings),
                    job_id,
                ),
            )
        conn.commit()

    for _, _, staged_path in job_files:
        try:
            Path(staged_path).unlink(missing_ok=True)
        except Exception:
            logger.warning("failed to remove staged import file %s", staged_path)


app = FastAPI(title="KMZ viewport demo", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup() -> None:
    ensure_import_staging_dir()
    try:
        with get_db_connection() as conn:
            conn.commit()
    except Exception:
        logger.exception("failed to ensure import schema at startup")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/map/stats")
def map_stats() -> dict[str, Any]:
    if MAP_DATA_BACKEND == "postgis":
        stats = get_postgis_store().stats()
        logger.info(
            "map_stats backend=postgis total=%s counts=%s bounds=%s",
            stats.get("total_features"),
            stats.get("counts_by_type"),
            stats.get("bounds"),
        )
        return stats
    stats = get_store().stats()
    stats["data_backend"] = "memory"
    logger.info(
        "map_stats backend=memory total=%s counts=%s bounds=%s",
        stats.get("total_features"),
        stats.get("counts_by_type"),
        stats.get("bounds"),
    )
    return stats


@app.get("/api/map/features")
def map_features(
    bbox: str = Query(..., description="minLng,minLat,maxLng,maxLat"),
    zoom: int = Query(14, ge=1, le=22),
    limit: int | None = Query(None, ge=1, le=200000),
) -> dict[str, Any]:
    try:
        bbox_values = [float(v) for v in bbox.split(",")]
        if len(bbox_values) != 4:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bbox must be minLng,minLat,maxLng,maxLat") from exc
    effective_limit = limit if limit is not None else default_feature_limit_for_zoom(zoom)

    if MAP_DATA_BACKEND == "postgis":
        try:
            result = get_postgis_store().search(bbox_values, zoom, effective_limit)
        except Exception as exc:
            logger.exception("map_features postgis query failed")
            raise HTTPException(status_code=500, detail="postgis feature query failed") from exc
        logger.info(
            "map_features backend=postgis bbox=%s zoom=%s limit=%s returned=%s total_in_view=%s returned_by_type=%s",
            bbox_values,
            zoom,
            effective_limit,
            result["meta"]["returned"],
            result["meta"]["total_in_view"],
            result["meta"].get("returned_by_type", {}),
        )
        result["meta"]["limit"] = effective_limit
        return result

    result = get_store().search(bbox_values, zoom, effective_limit)
    logger.info(
        "map_features backend=memory bbox=%s zoom=%s limit=%s returned=%s total_in_view=%s returned_by_type=%s",
        bbox_values,
        zoom,
        effective_limit,
        result["meta"]["returned"],
        result["meta"]["total_in_view"],
        result["meta"].get("returned_by_type", {}),
    )
    result["meta"]["limit"] = effective_limit
    return result


@app.get("/api/map/features/{feature_id}")
def feature_detail(feature_id: str) -> dict[str, Any]:
    if MAP_DATA_BACKEND == "postgis":
        try:
            feature = get_postgis_store().get_feature(feature_id)
            logger.info(
                "feature_detail backend=postgis id=%s type=%s source=%s attr_keys=%s",
                feature_id,
                feature["properties"].get("featureType"),
                feature["properties"].get("sourceFile"),
                len(feature["properties"].get("attributes", {})),
            )
            return feature
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="feature not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail="postgis detail query failed") from exc
    try:
        feature = get_store().get_feature(feature_id)
        logger.info(
            "feature_detail backend=memory id=%s type=%s source=%s attr_keys=%s",
            feature_id,
            feature["properties"].get("featureType"),
            feature["properties"].get("sourceFile"),
            len(feature["properties"].get("attributes", {})),
        )
        return feature
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="feature not found") from exc


@app.post("/api/imports")
async def create_import_job(background_tasks: BackgroundTasks, files: list[UploadFile] = File(...)) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="at least one .kmz file is required")

    ensure_import_staging_dir()
    job_id = str(uuid4())
    staged_records: list[dict[str, Any]] = []
    job_dir = IMPORT_STAGING_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        for upload in files:
            original_filename = normalize_upload_filename(upload.filename)
            staged_file_id = str(uuid4())
            staged_path = job_dir / f"{staged_file_id}-{original_filename}"
            with staged_path.open("wb") as fh:
                shutil.copyfileobj(upload.file, fh)
            size_bytes = staged_path.stat().st_size
            if size_bytes == 0:
                raise HTTPException(status_code=400, detail=f"empty upload is not allowed: {original_filename}")
            staged_records.append(
                {
                    "id": staged_file_id,
                    "original_filename": original_filename,
                    "staged_path": str(staged_path),
                    "file_size_bytes": size_bytes,
                    "file_checksum": file_checksum(staged_path),
                }
            )
    finally:
        for upload in files:
            await upload.close()

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.import_jobs (
                    id,
                    status,
                    requested_file_count,
                    imported_file_count,
                    imported_feature_count,
                    warning_count,
                    warnings
                )
                VALUES (%s::uuid, 'queued', %s, 0, 0, 0, '[]'::jsonb)
                """,
                (job_id, len(staged_records)),
            )
            for record in staged_records:
                cur.execute(
                    """
                    INSERT INTO public.import_job_files (
                        id,
                        job_id,
                        original_filename,
                        staged_path,
                        file_size_bytes,
                        file_checksum,
                        status,
                        imported_feature_count
                    )
                    VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, 'queued', 0)
                    """,
                    (
                        record["id"],
                        job_id,
                        record["original_filename"],
                        record["staged_path"],
                        record["file_size_bytes"],
                        record["file_checksum"],
                    ),
                )
        conn.commit()

    background_tasks.add_task(process_import_job, job_id)
    logger.info("import job queued id=%s files=%s", job_id, len(staged_records))
    return {"jobId": job_id, "status": "queued", "requestedFileCount": len(staged_records)}


@app.get("/api/imports/{job_id}")
def get_import_job(job_id: str) -> dict[str, Any]:
    job = fetch_import_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="import job not found")
    return job


@app.get("/api/imports")
def list_import_jobs(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id::text
                FROM public.import_jobs
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            job_ids = [row[0] for row in cur.fetchall()]
    return {"jobs": [fetch_import_job(job_id) for job_id in job_ids]}
