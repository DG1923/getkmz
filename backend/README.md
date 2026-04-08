# FastAPI backend demo

This demo reads `backend/data/*.kmz` once, keeps the features in memory, and only returns the features intersecting the current map viewport.

## Why this is better than loading all KMZ files at once

- the file is parsed once at startup, not on every request
- the frontend asks by `bbox + zoom`
- polygons and lines are simplified at lower zoom levels
- detail is fetched lazily when a user clicks a feature

## Run

```bash
cd backend
python -m venv .venv
. .venv/Scripts/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

## Endpoints

- `GET /api/health`
- `GET /api/map/stats`
- `GET /api/map/features?bbox=minLng,minLat,maxLng,maxLat&zoom=14`
- `GET /api/map/features/{feature_id}`

## Phase 1: PostGIS + Vector Tile Infrastructure

From repository root:

```bash
docker compose up -d postgis pg_tileserv
```

Import all KMZ files into PostGIS:

```bash
cd backend
uv sync
uv run python scripts/import_kmz_to_postgis.py
```

Check services:

- pg_tileserv landing page: `http://localhost:7800/`
- db table should exist: `public.kmz_features`

Notes:

- This phase is additive. Current FastAPI in-memory endpoints still work.
- The import script truncates `kmz_features` by default before reloading.
- Use `--no-truncate` to keep existing rows and upsert by `id`.
- FastAPI uses PostGIS for `/api/map/stats` and `/api/map/features/{id}` by default (`MAP_DATA_BACKEND=postgis`).
- Set `MAP_DATA_BACKEND=memory` if you want to force old in-memory behavior.

## Production next step (after phase 1)

For 5,000 files in production, replace in-memory loading with:

1. KMZ -> preprocess once
2. store geometry in PostGIS
3. add spatial index
4. serve `bbox + zoom`
5. move to vector tiles if traffic grows
