-- Run this once against an existing database to add the bbox column and index.
-- New databases get these automatically from 001_kmz_schema.sql.

ALTER TABLE public.kmz_features
    ADD COLUMN IF NOT EXISTS bbox float8[4];

-- Populate pre-computed bbox for all existing rows
UPDATE public.kmz_features
SET bbox = ARRAY[
    ST_XMin(Box2D(geom)),
    ST_YMin(Box2D(geom)),
    ST_XMax(Box2D(geom)),
    ST_YMax(Box2D(geom))
]
WHERE bbox IS NULL;

CREATE INDEX IF NOT EXISTS kmz_features_type_name_id_idx
    ON public.kmz_features (feature_type, name, id);
