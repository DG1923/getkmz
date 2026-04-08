# KMZ Import API

status: approved
owner: codex
date: 2026-04-08

## Problem
The repo can currently import KMZ files into PostGIS only through an operator-run CLI script that scans `backend/data/*.kmz`. There is no backend API for uploading key KMZ files, tracking import jobs, or safely refreshing PostGIS-backed map data from an application workflow.

## Goals
1. Add a backend API that accepts KMZ uploads and imports them into PostgreSQL/PostGIS.
2. Run imports as background jobs with status tracking and error reporting.
3. Reuse the existing KMZ parsing and PostGIS write logic rather than creating a second import path.
4. Keep imported data compatible with existing serving paths:
   - `GET /api/map/stats`
   - `GET /api/map/features`
   - `GET /api/map/features/{id}`
   - `public.kmz_features_tiles`

## Non-Goals
1. Building an operator frontend page in this phase.
2. Real-time collaborative editing or partial geometry editing.
3. External geocoding or address enrichment.
4. Full workflow orchestration with Redis/Celery or a separate worker service.

## Backend Design
### Shared importer
- Extract reusable import logic from `backend/scripts/import_kmz_to_postgis.py` into a shared backend module.
- Shared module responsibilities:
  - validate KMZ file path and extension
  - read supported KML layers
  - normalize metadata and geometry
  - write/upsert rows into `public.kmz_features`
  - refresh `public.kmz_features_tiles`

### Job execution model
- Use in-process background jobs for v1.
- API returns immediately with a job id.
- Job status is stored in Postgres.
- Import files are staged on disk under a dedicated backend-managed upload directory.

### API endpoints
- `POST /api/imports`
  - multipart upload of one or more `.kmz` files
  - creates a job record
  - stages uploaded files
  - schedules background import
  - returns `job_id`
- `GET /api/imports/{job_id}`
  - returns job status, file list, counts, warnings, and errors
- `GET /api/imports`
  - optional recent jobs listing for operators/debugging

## Data Model
### Existing table
- Keep `public.kmz_features` as the canonical serving table.

### New tables
- `public.import_jobs`
  - `id uuid primary key`
  - `status text not null`
  - `created_at timestamptz not null`
  - `started_at timestamptz null`
  - `finished_at timestamptz null`
  - `requested_file_count integer not null default 0`
  - `imported_file_count integer not null default 0`
  - `imported_feature_count integer not null default 0`
  - `warning_count integer not null default 0`
  - `error_summary text null`
  - `warnings jsonb not null default '[]'::jsonb`
- `public.import_job_files`
  - `id uuid primary key`
  - `job_id uuid not null references public.import_jobs(id) on delete cascade`
  - `original_filename text not null`
  - `staged_path text not null`
  - `file_size_bytes bigint not null`
  - `file_checksum text not null`
  - `status text not null`
  - `imported_feature_count integer not null default 0`
  - `error_message text null`

## Import Semantics
- API mode must not globally truncate `public.kmz_features`.
- Default behavior is source-file replacement:
  - before importing one staged KMZ file, delete rows where `source_file` matches that uploaded filename
  - insert refreshed rows for that file in the same transaction
- Preserve existing id generation based on file stem, feature type, and index for compatibility.
- Mark the job:
  - `queued`
  - `running`
  - `completed`
  - `completed_with_warnings`
  - `failed`

## Operational Flow
1. Client uploads one or more KMZ files to `POST /api/imports`.
2. Backend stores files in a staging directory and inserts `import_jobs` and `import_job_files` rows.
3. Background task processes staged files one by one.
4. Each file import runs through the shared importer and updates counters/status.
5. Tile view is refreshed after successful writes.
6. Client polls `GET /api/imports/{job_id}` until terminal status.

## Acceptance Criteria
1. API accepts KMZ uploads and returns a job id.
2. Job status endpoint reflects progress and failures.
3. Successful import writes rows into `public.kmz_features`.
4. Existing map APIs and tile view see the newly imported data.
5. Re-importing the same source filename replaces prior rows for that source instead of globally truncating the dataset.
6. Existing frontend build and map-serving paths remain functional.

## Test Plan
1. Upload a valid KMZ and verify job completion plus inserted rows.
2. Upload multiple KMZ files in one request and verify per-file status accounting.
3. Upload an invalid file and verify job/file error reporting without silent failure.
4. Re-import the same filename and verify source-file replacement behavior.
5. Verify `GET /api/map/stats`, `GET /api/map/features`, `GET /api/map/features/{id}`, and `public.kmz_features_tiles` reflect imported data after completion.

## Assumptions
1. This is an internal/admin API first, not an internet-exposed public upload feature.
2. In-process background jobs are acceptable for v1.
3. Frontend map UI remains unchanged for this phase.
4. Uploaded KMZ files can be staged on local disk before import.
