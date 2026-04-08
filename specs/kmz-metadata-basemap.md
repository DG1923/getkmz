# KMZ Metadata Visibility and Real Basemap

status: approved
owner: codex
date: 2026-04-07

## Problem
Current map rendering shows geometry, but most KMZ metadata is not visible in the frontend. Feature click interactions show limited fields, and map layer switching for real-world basemaps is not exposed.

## Goals
1. Preserve and return full KMZ attributes from backend API responses.
2. Display full feature metadata on click (popup + sidebar panel).
3. Provide production-ready real basemaps (street + satellite) with a layer switcher.

## Non-Goals
1. Vector tile pipeline migration.
2. Authentication/authorization around tile providers.
3. Backend pagination redesign beyond current viewport/limit behavior.

## Scope
### Backend
- Update KMZ ingestion to retain all non-geometry columns from each layer.
- Return GeoJSON `properties.attributes` object containing dynamic metadata fields.
- Preserve stable core fields in `properties`: `id`, `name`, `description`, `featureType`, `sourceFile`, `bbox`.
- Ensure JSON-safe values for attributes (convert unsupported scalar types to string).

### Frontend
- Extend TypeScript models for `attributes` and optional dynamic property keys.
- Update Leaflet click behavior:
  - popup: concise summary + selected key attributes.
  - sidebar: full metadata table for selected feature.
- Add basemap switch control with at least:
  - OpenStreetMap street
  - Esri World Imagery satellite
- Keep existing viewport loading behavior unchanged.

## API Response Contract
`GET /api/map/features`
- Response remains GeoJSON FeatureCollection.
- Each feature has:
  - `geometry`: valid GeoJSON geometry
  - `properties`: `{ id, name, description?, featureType, sourceFile, bbox, attributes }`
  - `attributes`: key/value map of all retained KMZ columns excluding standardized fields.

## Acceptance Criteria
1. Clicking polygon/line/point shows feature name/type/source and dynamic attributes.
2. Sidebar renders all feature attributes (including long descriptions).
3. `/api/map/features` response contains `properties.attributes` for each feature.
4. Map has visible basemap selector with street and satellite choices.
5. Frontend build succeeds (`npm run build`).
6. Backend import/runtime sanity check succeeds (`uv run python -c ...get_store().stats()`).

## Implementation Plan
1. Backend: preserve columns and add `attributes` serialization.
2. Frontend service: type updates for dynamic metadata.
3. Frontend map component: selected feature state + popup/sidebar render.
4. Frontend map component: add tile layer control and default basemap.
5. Validate with backend runtime check + frontend build.

## Risks and Mitigations
1. Non-serializable dataframe values -> sanitize to JSON-safe types.
2. Very large attribute payloads -> keep current viewport/limit and show truncated popup while full sidebar remains available.
3. KMZ schema variability -> robust optional rendering for missing keys.
