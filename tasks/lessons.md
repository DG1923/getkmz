# Lessons

## 2026-04-08

- When adding MapLibre `symbol` layers that use `text-field`, always include a valid top-level `glyphs` property in the style. Without it, the entire style can fail to load and no map layers render.
