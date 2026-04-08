from __future__ import annotations

import argparse
import os
from pathlib import Path

import psycopg
from app.kmz_importer import ensure_import_schema, import_kmz_files

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
DEFAULT_DB_URL = "postgresql://gis:gis@localhost:5432/gis"
def import_kmz(db_url: str, truncate: bool) -> tuple[int, int]:
    kmz_files = sorted(DATA_DIR.glob("*.kmz"))
    if not kmz_files:
        raise RuntimeError(f"No .kmz files found in {DATA_DIR}")
    with psycopg.connect(db_url) as conn:
        ensure_import_schema(conn)
        total_files, total_rows = import_kmz_files(conn, kmz_files, truncate=truncate)
        conn.commit()

    return total_files, total_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Import all backend/data/*.kmz into PostGIS kmz_features table")
    parser.add_argument(
        "--db-url",
        default=os.getenv("DATABASE_URL", DEFAULT_DB_URL),
        help="PostgreSQL connection URL. Defaults to DATABASE_URL env or local docker settings.",
    )
    parser.add_argument(
        "--no-truncate",
        action="store_true",
        help="Do not truncate table before import. Existing ids will be upserted.",
    )
    args = parser.parse_args()

    files, rows = import_kmz(db_url=args.db_url, truncate=not args.no_truncate)
    print(f"Imported {rows} features from {files} KMZ files into public.kmz_features")


if __name__ == "__main__":
    main()
