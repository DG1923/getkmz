# Production Map Performance Migration (Vector Tiles)

status: approved
owner: codex
date: 2026-04-07

## Problem
Current architecture sends GeoJSON features per viewport from FastAPI and renders them directly in Leaflet. With tens of thousands of features, initial load and interaction latency are high.

## Goals
1. Reduce initial map load and pan/zoom latency to production-acceptable levels.
2. Keep full feature metadata available on click.
3. Preserve existing FastAPI backend as metadata/detail API.
4. Use real basemaps with clear production guidance.

## Non-Goals
1. Rewriting the entire backend into a monolith tile server.
2. Building a full GIS ETL platform.
3. Implementing auth/tenant isolation in this phase.

## Target Architecture
- Data store: PostgreSQL + PostGIS
- Tile delivery: `pg_tileserv` (or `Martin`) serving MVT (`.pbf`)
- Frontend renderer: MapLibre GL JS (WebGL)
- Metadata/detail API: existing FastAPI endpoint `GET /api/map/features/{feature_id}`
- Basemap: hosted street/satellite provider with API key and SLA
- Caching: CDN in front of tile server

## Why This Works
1. Vector tiles transfer only visible/needed geometry by zoom tile.
2. WebGL rendering scales far better than Leaflet GeoJSON layers.
3. PostGIS spatial indexes accelerate tile queries.
4. Detail-on-click avoids embedding huge metadata payloads in every tile.

## Data Model
Table: `kmz_features`
- `id text primary key`
- `feature_type text not null`
- `name text`
- `description text`
- `source_file text not null`
- `properties jsonb not null`
- `geom geometry(Geometry, 4326) not null`

Indexes:
- `CREATE INDEX kmz_features_geom_gix ON kmz_features USING GIST (geom);`
- `CREATE INDEX kmz_features_type_idx ON kmz_features(feature_type);`
- optional `CREATE INDEX kmz_features_props_gin ON kmz_features USING GIN (properties);`

## API Contracts
### Vector Tile Endpoint
- `GET /public.kmz_features/{z}/{x}/{y}.pbf` (from tile server)
- Includes minimal fields: `id`, `feature_type`, `name`, `source_file`

### FastAPI Detail Endpoint
- `GET /api/map/features/{id}`
- Returns full properties for sidebar/popup.

## Frontend Contract (MapLibre)
1. Add vector source from tile server URL template.
2. Add style layers for polygon/line/point.
3. On click, read feature `id` and call FastAPI detail endpoint.
4. Display result in sidebar/popup.

## Basemap Recommendation
1. Street: MapTiler Streets (or OSM-compatible hosted provider).
2. Satellite: Esri/MapTiler satellite with proper licensing.
3. Avoid relying on public OSM tile endpoint as sole production source.

## Rollout Plan
### Phase 1 (Low risk)
- Keep existing Leaflet map in production.
- Add PostGIS import pipeline and tile server in parallel.
- Validate tile correctness and performance in staging.

### Phase 2 (Frontend migration)
- Introduce MapLibre component behind feature flag.
- Implement click -> detail API integration.
- Compare performance and correctness with Leaflet path.

### Phase 3 (Cutover)
- Enable MapLibre/vector tiles by default.
- Keep old endpoint for fallback for one release cycle.
- Add caching + monitoring dashboards.

## Acceptance Criteria
1. Initial map interaction under 2s on typical broadband after app boot.
2. Pan/zoom updates under 300ms at city zoom levels in staging.
3. Clicking feature returns and displays full metadata.
4. Frontend uses real basemap + vector tile overlay.
5. Backend and tile server health checks integrated.

## Operational Notes
1. Use connection pooling for tile server DB access.
2. Add CDN cache headers for tile responses.
3. Track tile request rate, cache hit ratio, p95 tile latency.
4. Add automated refresh pipeline for new KMZ data.

## Implementation Tasks (Next Actionable Set)
1. Add `docker-compose` for `postgres+postgis` and `pg_tileserv`.
2. Create Python import script: KMZ -> `kmz_features` table.
3. Add FastAPI detail endpoint query from PostGIS (not in-memory GeoPandas).
4. Add Angular MapLibre map component with vector layer styles.
5. Add feature flag to switch old/new map path.
