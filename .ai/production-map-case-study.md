# Production Map Case Study

Date: 2026-04-08
Repo: `E:\tmp\getkmz`

## Executive Summary

The current lag is primarily caused by the frontend loading and rendering too much GeoJSON at once in Leaflet, not by the absence of a viewport API.

This repo already has:

- a viewport-aware backend endpoint: `GET /api/map/features?bbox=...&zoom=...`
- geometry simplification by zoom
- an existing PostGIS + `pg_tileserv` direction for vector tiles

The main immediate problem is that the frontend is still configured to load the full dataset once on startup.

For production, the recommended path is:

1. Short term: switch Leaflet to true viewport-by-viewport loading and reduce label pressure.
2. Medium term: move rendering from Leaflet GeoJSON to MapLibre + vector tiles.
3. If the dataset is mostly static: strongly consider pre-generated tiles or PMTiles delivered from object storage/CDN.

## Current Architecture

### Frontend

- Angular + Leaflet
- Geometry is rendered client-side using `L.geoJSON(...)`
- Permanent labels are rendered as Leaflet tooltips
- Click details are fetched by feature id

Relevant code:

- `frontend/src/app/map/map.component.ts`

Key findings:

- `LOAD_FULL_DATA_ON_START = true`
- on startup, the app requests `getFeatures(stats.bounds, 14, desiredLimit)`
- this bypasses viewport streaming and loads nearly the whole dataset into the browser

### Backend

- FastAPI
- Two data paths:
  - in-memory `GeoPandas`
  - PostGIS-backed search
- `/api/map/features` accepts `bbox`, `zoom`, and `limit`
- backend simplifies geometry by zoom before returning GeoJSON

Relevant code:

- `backend/app/main.py`

## Measured Local Bottlenecks

Measured against the in-memory store over the full dataset bounds.

Dataset size:

- total features: `60,909`

Search and serialization cost:

- limit `600`: `4.777s`, payload `0.35 MB`, labels `165`
- limit `5,000`: `7.195s`, payload `2.89 MB`, labels `1,633`
- limit `20,000`: `14.137s`, payload `11.43 MB`, labels `6,729`
- limit `60,909`: `30.484s`, payload `34.70 MB`, labels `12,157`

Zoom-related behavior for `limit=600`:

- zoom `10`: `4.597s`
- zoom `12`: `4.265s`
- zoom `14`: `4.678s`
- zoom `16`: `0.805s`
- zoom `18`: `0.727s`

Interpretation:

1. Full-dataset GeoJSON is too large for a responsive browser path.
2. The payload size alone is already expensive before Leaflet begins styling, layering, and labeling.
3. At lower zooms, the viewport contains many more features, and simplification still does not make the current approach cheap enough.
4. Permanent labels increase render pressure materially because thousands of tooltip DOM elements may be created.

## Root Cause Analysis

### Immediate bottleneck

The frontend is configured for full-load mode instead of viewport mode.

Evidence:

- `frontend/src/app/map/map.component.ts:11`
- `frontend/src/app/map/map.component.ts:264`
- `frontend/src/app/map/map.component.ts:280`

This means the browser receives a large GeoJSON response for the entire dataset extent and renders it in one `Leaflet` layer.

### Secondary bottleneck

Leaflet is the wrong renderer for large polygon/line datasets if the target is production-grade smoothness during zoom/pan.

Why:

- Leaflet renders GeoJSON on the CPU
- every feature is styled individually
- permanent labels add many tooltip elements
- feature count grows sharply when zooming out

### Backend status

The backend is not the primary blocker for switching to viewport loading now.

Evidence:

- `backend/app/main.py` already filters by `bbox`
- `backend/app/main.py` already uses `ST_Intersects`
- `backend/app/main.py` already simplifies geometry by zoom

The backend becomes the bottleneck only when you want true production-scale rendering across very large extents and many users. At that point, GeoJSON-over-HTTP is the wrong delivery format and tiles become necessary.

## Why The Tile URLs Feel Fast

Example URLs provided:

- `https://s3-han02.fptcloud.com/.../14/12979/7201.png`
- `https://l5cfglaebpobj.vcdn.cloud/.../14/12977/7202.png`
- `https://mt0.google.com/vt/lyrs=s,h&x=12980&y=7200&z=14`

These are tile-style requests keyed by `z/x/y`.

That architecture is fast because the browser usually only does this:

- request a small set of tiles for the current viewport
- decode image or vector tile payloads
- draw tiles, not tens of thousands of raw application features

The heavy work has already been shifted out of the browser into:

- server-side tile generation
- tile pyramid structure
- clipping to tile bounds
- caching at CDN or storage edge

So even if a tile visually represents many polygons, the frontend is not instantiating those polygons as individual Leaflet objects.

## Production Architecture Options

### Option A: Leaflet + viewport GeoJSON

Use this only as the next short-term stabilization step.

Changes:

- set `LOAD_FULL_DATA_ON_START = false`
- rely on `moveend/zoomend` + `bbox`
- keep click-to-detail
- disable or heavily restrict permanent labels at low zoom

Pros:

- smallest code change
- reuses current backend
- likely removes the worst startup lag immediately

Cons:

- still not ideal for very large polygon datasets
- still CPU-bound in browser
- still vulnerable to lag when zoomed out or when labels are dense

### Option B: PostGIS + `pg_tileserv` + MapLibre

This is the recommended production path for an interactive app with many polygons and dynamic filtering/detail.

Architecture:

- store geometry in PostGIS
- serve vector tiles from `pg_tileserv`
- render with MapLibre GL JS
- fetch full metadata separately by feature id

Pros:

- viewport naturally handled by tile requests
- WebGL renderer is materially better for large datasets
- property payload can be kept slim in tiles
- detail panel remains available via separate API

Cons:

- more moving pieces than the current Leaflet path
- requires style migration and operational setup

### Option C: Pre-generated tiles / PMTiles for mostly static data

If your polygons do not change often, this is often the cleanest production architecture.

Architecture:

- pre-generate raster tiles or vector tiles offline
- store them in object storage
- serve through CDN
- keep a separate detail API if needed

Pros:

- very fast global distribution
- simple runtime infrastructure
- aligns with the `z/x/y` tile pattern you observed

Cons:

- update pipeline is batch-oriented
- dynamic filtering is more limited unless paired with a detail/search API

## Recommended Production Direction For This Repo

### Phase 1: Stabilize current app

1. Turn off full startup load.
2. Use viewport-by-viewport loading only.
3. Show permanent labels only at high zoom, or only for selected features.
4. Lower default `limit` when zoomed out.

Expected outcome:

- much better startup time
- noticeably lower browser memory and DOM pressure
- still acceptable for internal/demo use

### Phase 2: Ship production renderer

1. Keep FastAPI for stats and feature detail.
2. Use PostGIS as the canonical geometry store.
3. Serve MVT from `pg_tileserv`.
4. Render with MapLibre instead of Leaflet for the main layer.

Expected outcome:

- smooth pan/zoom at broader extents
- far lower client render cost
- better production scaling

### Phase 3: Optimize hosting model

Pick one:

- dynamic tile server for frequently changing data
- PMTiles or pre-generated tiles on object storage/CDN for mostly static data

## Concrete Bottleneck Ranking

From highest impact to lowest:

1. Full-dataset startup fetch in the frontend.
2. Leaflet client-side rendering of thousands of polygons/lines.
3. Permanent label density.
4. GeoJSON payload size and JSON parsing.
5. In-memory backend path for large production workloads.

## Decision

The correct production recommendation is not “optimize Leaflet harder”.

It is:

1. switch to real viewport loading immediately
2. then move to vector tiles for production

If your data refreshes infrequently, pre-generated tiles or PMTiles are likely the strongest final form.

## Sources

Primary sources used for the production recommendation:

- MapLibre large-data guide: https://maplibre.org/maplibre-gl-js/docs/guides/large-data/
- MapLibre GL JS project page: https://maplibre.org/projects/gl-js/
- `pg_tileserv` documentation / repo: https://github.com/CrunchyData/pg_tileserv
- PostGIS `ST_AsMVTGeom`: https://postgis.net/docs/en/ST_AsMVTGeom.html
- PostGIS spatial index FAQ: https://postgis.net/documentation/faq/spatial-indexes/
- MapLibre PMTiles support note: https://maplibre.org/roadmap/martin-tile-server/data-pmtiles

Local evidence came from this repo and timing checks executed on 2026-04-08.
