CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS public.kmz_features (
    id text PRIMARY KEY,
    feature_type text NOT NULL,
    name text,
    description text,
    source_file text NOT NULL,
    properties jsonb NOT NULL DEFAULT '{}'::jsonb,
    geom geometry(Geometry, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS kmz_features_geom_gix
    ON public.kmz_features
    USING GIST (geom);

CREATE INDEX IF NOT EXISTS kmz_features_feature_type_idx
    ON public.kmz_features (feature_type);

CREATE INDEX IF NOT EXISTS kmz_features_properties_gin
    ON public.kmz_features
    USING GIN (properties);

-- Pre-computed bbox avoids re-reading geometry for Box2D on every query
ALTER TABLE public.kmz_features
    ADD COLUMN IF NOT EXISTS bbox float8[4];

CREATE INDEX IF NOT EXISTS kmz_features_type_name_id_idx
    ON public.kmz_features (feature_type, name, id);

CREATE TABLE IF NOT EXISTS public.import_jobs (
    id uuid PRIMARY KEY,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    started_at timestamptz NULL,
    finished_at timestamptz NULL,
    requested_file_count integer NOT NULL DEFAULT 0,
    imported_file_count integer NOT NULL DEFAULT 0,
    imported_feature_count integer NOT NULL DEFAULT 0,
    warning_count integer NOT NULL DEFAULT 0,
    error_summary text NULL,
    warnings jsonb NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS public.import_job_files (
    id uuid PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES public.import_jobs(id) ON DELETE CASCADE,
    original_filename text NOT NULL,
    staged_path text NOT NULL,
    file_size_bytes bigint NOT NULL,
    file_checksum text NOT NULL,
    status text NOT NULL,
    imported_feature_count integer NOT NULL DEFAULT 0,
    error_message text NULL
);

DROP VIEW IF EXISTS public.kmz_features_tiles;
CREATE VIEW public.kmz_features_tiles AS
SELECT
    id,
    feature_type,
    NULLIF(BTRIM(properties ->> 'Name'), '') AS label_text,
    name,
    source_file,
    geom
FROM public.kmz_features;
