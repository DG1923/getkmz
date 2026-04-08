# Permanent Map Labels

status: approved
owner: codex
date: 2026-04-08

## Problem
The map renders KMZ geometry and exposes metadata on click, but it does not show permanent text labels like the reference GIS view. The KMZ files store visible text mostly in KML `name`/`description` fields rather than structured `ExtendedData` columns.

## Goals
1. Render permanent labels for features that have real KML names.
2. Avoid labeling generated fallback names such as `Point 123`.
3. Preserve existing click popup and sidebar metadata behavior.
4. Keep the implementation dependency-free by using Leaflet tooltips.

## Scope
### Backend
- Add `properties.labelText` to feature responses.
- Derive `labelText` from the original KML `Name` only when it is a meaningful non-empty value.
- Keep existing `properties.name`, `description`, and `attributes` unchanged.

### Frontend
- Add `labelText` to the TypeScript feature model.
- Bind permanent Leaflet tooltips for features with `labelText`.
- Use feature-type CSS classes so labels remain readable on satellite basemaps.

## Acceptance Criteria
1. Features with real KML names such as `CLN`, `ONT`, and `DaCapGCN` render labels on the map.
2. Generated fallback names are not rendered as permanent labels.
3. Clicking a feature still opens the existing detail popup and sidebar.
4. Frontend build succeeds.
5. Backend response sanity check confirms feature properties include `labelText`.
