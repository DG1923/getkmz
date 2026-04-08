# Three-Phase Production Map Plan

status: approved
owner: codex
date: 2026-04-08

## Problem
The current map path still loads and renders too much GeoJSON in the browser. This causes startup lag and poor zoomed-out performance. The backend already exposes a viewport-aware `bbox + zoom` API, but the frontend is not using it as the default rendering path. For production, the app also needs a tile-based rendering architecture and a static-delivery strategy suitable for mostly-static datasets.

## Goals
1. Make viewport-by-viewport loading the default behavior immediately.
2. Make PostGIS the canonical backend path for map stats, viewport features, and detail retrieval.
3. Move the main rendered geometry layer from Leaflet GeoJSON to MapLibre + vector tiles.
4. Prepare a production deployment model optimized for mostly-static geometry with caching and rollback support.

## Non-Goals
1. Near-real-time editing workflows.
2. Full search/index product design beyond existing feature detail APIs.
3. Authentication or tenant isolation in this phase.

## Phase 1
### Backend
- Make PostGIS the default and canonical source for:
  - `GET /api/map/stats`
  - `GET /api/map/features`
  - `GET /api/map/features/{id}`
- Verify response parity between memory and PostGIS paths for:
  - `id`
  - `featureType`
  - `bbox`
  - `attributes`
  - `labelText`
- Fix any PostGIS mismatches so viewport queries return correct geometry and properties.
- Add zoom-tiered default limits for `/api/map/features` if needed to avoid oversized low-zoom responses.

### Frontend
- Turn off full-startup loading and remove the dataset-wide render request path.
- Enable viewport-by-viewport loading as the default path using:
  - `moveend`
  - `zoomend`
  - current `bbox`
  - current `zoom`
- Keep click-to-detail behavior unchanged.
- Reduce label pressure in the GeoJSON path:
  - no permanent labels at low zoom
  - labels enabled only above configured zoom thresholds
  - allow per-feature-type label thresholds if needed

### Acceptance Criteria
1. App startup no longer requests full dataset bounds for the main rendered layer.
2. Frontend viewport movement triggers bounded `/api/map/features` calls.
3. PostGIS and memory output shapes match for sampled features.
4. Labels are suppressed at low zoom and appear only at configured zoom levels.

## Phase 2
### Tile Rendering
- Make MapLibre the default main-layer renderer.
- Serve the main geometry layer as MVT from PostGIS via `pg_tileserv` or an equivalent tile endpoint.
- Keep FastAPI as the full-detail metadata API.
- Do not place full metadata in tiles. Tile payload should stay minimal:
  - `id`
  - `feature_type`
  - `name` and/or `labelText`
  - any styling keys needed by the map layer

### Frontend Map Contract
- Add a vector tile source for the main overlay.
- Keep basemap switching, but ensure the data overlay is tile-based rather than raw GeoJSON.
- On click, resolve `feature_id` from the rendered vector feature and fetch sidebar/popup detail from FastAPI.
- Implement MapLibre label rules with zoom-dependent visibility and density control.

### Acceptance Criteria
1. Main pan/zoom rendering is driven by tile requests rather than large GeoJSON responses.
2. Clicking rendered geometry still loads full metadata from FastAPI.
3. Labels behave correctly across zoom levels without causing severe zoomed-out clutter.

## Phase 3
### Production Delivery Model
- Default production strategy for mostly-static data:
  - generate vector tiles ahead of time or package them as PMTiles
  - publish them to object storage
  - serve them through CDN
  - retain PostGIS + FastAPI for metadata/detail and refresh workflows
- Keep live PostGIS tile serving available only as an optional path if frequent updates become necessary later.

### Hardening
- Add versioned tile URLs or versioned PMTiles assets.
- Add cache headers appropriate for CDN delivery.
- Add health checks for:
  - API availability
  - tile availability
  - detail endpoint availability
- Add a refresh workflow that rebuilds and publishes a new tile version only when source KMZ/KML changes.
- Support rollback to the previous published tile version.
- Track:
  - tile latency
  - API latency
  - cache hit ratio
  - client error rate

### Acceptance Criteria
1. Production traffic for the main overlay is served primarily from CDN/object storage rather than live geometry queries.
2. Tile assets are cacheable and versioned.
3. A new publish can be rolled back safely.

## Public Interfaces
### FastAPI
- `GET /api/map/features`
  - remains `bbox + zoom (+ limit)`
  - frontend usage becomes strictly viewport-scoped
  - server may apply zoom-tiered limits
- `GET /api/map/features/{id}`
  - remains the authoritative detail endpoint

### Tile Interface
- Add a vector tile source in Phase 2
- Add a versioned PMTiles or pre-generated MVT asset path in Phase 3

## Test Plan
### Phase 1
- Verify no startup render request uses dataset-wide bounds.
- Verify viewport pan/zoom triggers bounded `/api/map/features` requests.
- Compare memory vs PostGIS response shapes for sample features.
- Verify label visibility gates by zoom.

### Phase 2
- Verify tile requests follow `z/x/y` behavior.
- Verify vector feature click resolves `feature_id` and loads FastAPI detail.
- Validate pan/zoom responsiveness against the previous Leaflet GeoJSON path.

### Phase 3
- Verify tile assets are cacheable and versioned.
- Verify CDN-served overlay still supports detail lookup.
- Verify publish and rollback workflow.
- Validate p95 tile latency, p95 detail latency, and cache hit ratio in staging.

## Assumptions
1. PostGIS remains the source of truth for geometry and feature ids.
2. Full metadata should not travel in vector tiles.
3. Dataset updates are infrequent enough that PMTiles or pre-generated MVT is the preferred Phase 3 default.
4. Leaflet may remain only as a temporary fallback during migration.
