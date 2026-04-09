# PostGIS Upload Workflow And Data Pipeline

Date: 2026-04-09
Repo: `E:\tmp\getkmz`

## Executive Summary

This project has two separate runtime concerns:

1. upload/import workload
2. map-browsing/render workload

They use the same database, but they are not the same pipeline.

The upload path stages KMZ files under [backend/uploads](/E:/tmp/getkmz/backend/uploads), parses them, and writes full features into PostGIS. After the raw feature table is updated, the backend rebuilds a simplified tile cache for rendering.

The browsing path does not read KMZ files directly. It reads PostGIS:

- full feature detail comes from `public.kmz_features`
- vector tile rendering comes from `public.kmz_features_tile_cache` through `public.kmz_features_tile(z, x, y)`

So the file upload is only a temporary input source. The source of truth after import is PostGIS.

## System Boundaries

### Input boundary

- user uploads one or more `.kmz` files via `POST /api/imports`
- files are staged temporarily under [backend/uploads](/E:/tmp/getkmz/backend/uploads)

### Processing boundary

- the backend parses KMZ/KML layers with GeoPandas
- geometry and metadata are normalized
- rows are written into `public.kmz_features`

### Optimization boundary

- simplified geometries are materialized into `public.kmz_features_tile_cache`
- `pg_tileserv` serves vector tiles from a SQL function over that cache

### Serving boundary

- FastAPI serves stats, detail, import status, and fallback viewport search
- MapLibre gets vector tiles through Nginx -> `pg_tileserv`

## End-To-End Workflow

```mermaid
flowchart TD
    A[User uploads KMZ files] --> B[FastAPI POST /api/imports]
    B --> C[Write staged files to backend/uploads/<job_id>]
    B --> D[Insert public.import_jobs row]
    B --> E[Insert public.import_job_files rows]
    B --> F[Start background job process_import_job(job_id)]

    F --> G[Read staged KMZ]
    G --> H[GeoPandas reads KML layers from KMZ]
    H --> I[Normalize feature_type, name, description, properties, geom]
    I --> J[Delete old rows by source_file]
    J --> K[Insert rows into public.kmz_features]
    K --> L[Repeat per uploaded file]
    L --> M[Refresh public.kmz_features_tile_cache]
    M --> N[Update import_jobs to completed]
    N --> O[Delete staged upload files]
```

## Data Pipeline

```mermaid
flowchart LR
    A[KMZ upload] --> B[backend/uploads temporary files]
    B --> C[kmz_importer.py]
    C --> D[public.kmz_features full-detail table]
    D --> E[refresh_kmz_features_tile_cache()]
    E --> F[public.kmz_features_tile_cache render table]

    D --> G[FastAPI GET /api/map/features/{id}]
    D --> H[FastAPI GET /api/map/features fallback]
    F --> I[public.kmz_features_tile z x y]
    I --> J[pg_tileserv]
    J --> K[MapLibre vector tiles]
```

## Canonical Data Model

### `public.kmz_features`

This is the canonical feature store after import.

Purpose:

- full geometry storage
- full metadata storage
- authoritative detail lookup
- fallback viewport search source

Main fields:

- `id`
- `feature_type`
- `name`
- `description`
- `source_file`
- `properties`
- `geom`

This table is the system of record for imported geometry and metadata.

### `public.kmz_features_tile_cache`

This is the render-optimized table.

Purpose:

- reduce live tile-generation cost
- avoid simplifying full geometry on every tile request
- keep tile payload minimal

Main fields:

- `id`
- `feature_type`
- `label_text`
- `name`
- `geom_low`
- `geom_mid`
- `geom_high`
- `geom_full`

This table is not the source of truth. It is a derived cache built from `public.kmz_features`.

### Import status tables

`public.import_jobs`

- one row per import job
- tracks queued/running/completed/failed lifecycle

`public.import_job_files`

- one row per uploaded file inside a job
- tracks per-file outcome and feature counts

## Runtime Read Paths

### Upload/import path

During import, the backend reads from staged files and writes to PostGIS.

```mermaid
sequenceDiagram
    participant U as User
    participant API as FastAPI
    participant FS as backend/uploads
    participant DB as PostGIS

    U->>API: POST /api/imports with KMZ files
    API->>FS: Save staged upload files
    API->>DB: Insert import_jobs/import_job_files
    API-->>U: jobId queued

    API->>FS: Read staged KMZ files
    API->>DB: Replace rows in public.kmz_features
    API->>DB: Refresh public.kmz_features_tile_cache
    API->>DB: Mark job completed
    API->>FS: Delete staged files
```

Important point:

- while the import job is running, geometry and metadata are being read from the staged KMZ files
- after import completes, runtime serving no longer depends on those files

### Map-browsing path

During browsing, the app reads from PostGIS only.

```mermaid
sequenceDiagram
    participant Browser as Browser
    participant UI as Angular + MapLibre
    participant GW as Nginx Gateway
    participant TS as pg_tileserv
    participant API as FastAPI
    participant DB as PostGIS

    Browser->>UI: Pan / zoom
    UI->>GW: GET /tiles/public.kmz_features_tile/{z}/{x}/{y}.pbf
    GW->>TS: proxy tile request
    TS->>DB: call public.kmz_features_tile(z,x,y)
    DB-->>TS: vector tile bytes
    TS-->>GW: tile response
    GW-->>UI: tile response
    UI-->>Browser: render geometry

    Browser->>UI: Click feature
    UI->>GW: GET /api/map/features/{id}
    GW->>API: proxy API request
    API->>DB: SELECT from public.kmz_features by id
    DB-->>API: full geometry + metadata
    API-->>GW: JSON response
    GW-->>UI: detail response
```

Important point:

- vector rendering uses `public.kmz_features_tile_cache`
- feature detail uses `public.kmz_features`
- uploaded KMZ files are not used here

## Import Job Lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    running --> completed
    running --> completed_with_warnings
    running --> failed
```

Meaning:

- `queued`: upload has been accepted and staged
- `running`: files are being parsed and written
- `completed`: all files succeeded and tile cache refresh finished
- `completed_with_warnings`: at least one file failed, but some data succeeded
- `failed`: no files imported successfully

## Source Of Truth Clarification

This is the most important mental model:

### Before import finishes

- temporary source: staged KMZ file in [backend/uploads](/E:/tmp/getkmz/backend/uploads)

### After import finishes

- source of truth: `public.kmz_features`
- render cache: `public.kmz_features_tile_cache`

So:

- geometry does not come from the upload file during map rendering
- metadata does not come from the upload file during map rendering
- both come from PostGIS after import

The staged upload file is just an ETL input.

## Why The Tile Cache Exists

Without a render cache, every tile request would have to:

- read full geometry
- simplify geometry live
- transform geometry
- clip to tile bounds
- encode vector tiles

That is expensive during pan/zoom.

The tile cache exists to move part of that cost out of the hot path:

- simplified geometries are computed once during import/cache refresh
- tile requests choose a precomputed geometry version by zoom

This reduces disk reads and CPU per request, although live tile generation is still the primary browsing bottleneck.

## Current Bottleneck Split

### Import bottleneck

When uploads are in progress, the expensive steps are:

1. reading/parsing large KMZ files
2. writing many rows into `public.kmz_features`
3. rebuilding `public.kmz_features_tile_cache`

This affects:

- import duration
- temporary database write load
- responsiveness of status polling if DB connection settings are weak

### Browsing bottleneck

When the user moves the map, the expensive step is:

- live execution of `public.kmz_features_tile(z, x, y)` through `pg_tileserv`

Measured local evidence:

- FastAPI viewport query sample: about `25 ms`
- tile-function sample: about `509 ms`

So current map lag is dominated by tile generation, not by the detail endpoint.

## Design Intent

The architecture is designed around separation of concerns:

### Upload/import

- accept files
- stage files
- parse files
- persist canonical features
- refresh render cache

### Serving

- render via vector tiles
- fetch full metadata only on demand
- avoid pushing full metadata through tile responses

This is the correct architecture shape for large spatial datasets because it avoids treating the upload artifact as the live data source.

## Operational Notes

### Upload directory

Directory:

- [backend/uploads](/E:/tmp/getkmz/backend/uploads)

Role:

- temporary staging only
- should not be treated as production serving storage

### Gateway

The frontend is routed through:

- `/api`
- `/tiles`

This hides direct backend ports and gives one place to control timeouts/keepalive.

### Database instrumentation

The stack now supports:

- `pg_stat_statements`
- `auto_explain`

This is used to distinguish:

- import-time DB hotspots
- browsing-time DB hotspots

## Recommended Next Documentation Extensions

If you want a deeper system-design package, the next useful docs would be:

1. table-by-table schema reference
2. API contract reference for import/status/map endpoints
3. failure-mode document
4. performance tuning runbook
5. migration roadmap toward pre-generated tiles or PMTiles

## Relevant Local Files

- [main.py](/E:/tmp/getkmz/backend/app/main.py)
- [kmz_importer.py](/E:/tmp/getkmz/backend/app/kmz_importer.py)
- [001_kmz_schema.sql](/E:/tmp/getkmz/backend/db/init/001_kmz_schema.sql)
- [docker-compose.yml](/E:/tmp/getkmz/docker-compose.yml)
- [default.conf](/E:/tmp/getkmz/deploy/nginx/default.conf)
- [map-api.service.ts](/E:/tmp/getkmz/frontend/src/app/services/map-api.service.ts)
- [map.component.ts](/E:/tmp/getkmz/frontend/src/app/map/map.component.ts)
