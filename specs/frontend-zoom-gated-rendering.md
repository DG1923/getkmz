# Frontend Zoom-Gated Rendering

status: approved
owner: codex
date: 2026-04-09

## Problem
Even with viewport-scoped loading, zooming out to a large viewport still causes too much data to be requested and rendered. The frontend currently treats the main map layer as available at every zoom level, which keeps low-zoom browsing expensive and increases tile/request pressure.

## Goals
1. Reduce frontend-induced load at low zoom levels.
2. Avoid rendering detailed parcel geometry when the viewport is too large to support it efficiently.
3. Keep the detailed layer available at mid and high zoom.
4. Make the fallback Leaflet path less aggressive during panning and zooming.
5. Preserve click-to-detail behavior when the detailed layer is visible.

## Non-Goals
1. Replacing the backend tile/function strategy in this change.
2. Adding a new backend summary layer.
3. Redesigning map styling beyond zoom-gated visibility and request behavior.

## Frontend Design
### MapLibre
- Introduce a frontend zoom threshold below which the detailed KMZ vector tile layers are hidden entirely.
- Apply `minzoom` consistently to:
  - polygon fill
  - polygon outline
  - line layer
  - point layer
  - all label layers
- Use stricter thresholds for labels than for geometry.
- When below the detailed-layer threshold:
  - do not show KMZ geometry
  - ignore feature click handling for hidden layers
  - show a status message indicating that detail appears at higher zoom

### Leaflet fallback
- Gate fallback feature requests by zoom:
  - below the configured threshold, do not call `/api/map/features`
  - clear any existing fallback geometry layer
  - show a status message indicating the zoom requirement
- Increase debounce and keep `switchMap` request cancellation so in-flight requests are replaced during rapid movement.

### Thresholds
- Add explicit frontend constants for:
  - detailed geometry minimum zoom
  - label minimum zoom by feature type
- Use one detailed geometry threshold for all feature types in this phase for simplicity.

## User Experience
- Low zoom:
  - basemap remains visible
  - detailed overlay hidden
  - status text explains that parcel detail loads only at closer zoom
- Mid/high zoom:
  - detailed overlay visible
  - clicks continue to fetch feature detail
  - labels appear only at their existing higher thresholds

## Acceptance Criteria
1. MapLibre does not render the detailed KMZ overlay below the configured geometry threshold.
2. Leaflet fallback does not issue `/api/map/features` requests below the configured geometry threshold.
3. Existing detail click behavior still works at allowed zoom levels.
4. The frontend build succeeds after the change.

## Test Plan
1. Verify low zoom hides the detailed overlay in MapLibre.
2. Verify low zoom in Leaflet fallback clears features and suppresses API requests.
3. Verify mid/high zoom re-enables geometry rendering automatically.
4. Verify clicking a visible feature still loads detail.
5. Run the Angular production build.

## Assumptions
1. It is acceptable in this stage to hide detailed parcel data entirely at low zoom.
2. A future phase may add a separate coarse summary layer for low zoom, but that is out of scope here.
