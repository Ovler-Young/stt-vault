import fcntl
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..assets.db_asset_records import recorded_at_from_filename
from .db_connection import transaction

ASSET_MIGRATION_COLUMNS = {
    "parent_folder_id": "TEXT REFERENCES folders(id) ON DELETE SET NULL",
    "title": "TEXT",
    "recorded_at": "INTEGER",
    "summary_status": "TEXT",
    "summary_text": "TEXT",
    "summary_error": "TEXT",
    "summary_model": "TEXT",
    "summary_updated_at": "INTEGER",
}
ASSET_COLUMN_DEFINITIONS = (
    ("id", "TEXT PRIMARY KEY"),
    ("filename", "TEXT NOT NULL"),
    ("title", ASSET_MIGRATION_COLUMNS["title"]),
    ("recorded_at", ASSET_MIGRATION_COLUMNS["recorded_at"]),
    ("media_type", "TEXT NOT NULL"),
    ("parent_folder_id", ASSET_MIGRATION_COLUMNS["parent_folder_id"]),
    ("original_path", "TEXT NOT NULL"),
    ("wav_path", "TEXT"),
    ("duration", "REAL"),
    ("status", "TEXT NOT NULL"),
    ("error", "TEXT"),
    ("created_at", "INTEGER NOT NULL"),
    ("updated_at", "INTEGER NOT NULL"),
    ("diarization_stats", "TEXT"),
    ("raw_segments", "TEXT"),
    ("merged_segments", "TEXT"),
    ("speaker_centroids", "TEXT"),
    ("transcript_segments", "TEXT"),
    ("exports", "TEXT"),
    ("summary_status", ASSET_MIGRATION_COLUMNS["summary_status"]),
    ("summary_text", ASSET_MIGRATION_COLUMNS["summary_text"]),
    ("summary_error", ASSET_MIGRATION_COLUMNS["summary_error"]),
    ("summary_model", ASSET_MIGRATION_COLUMNS["summary_model"]),
    ("summary_updated_at", ASSET_MIGRATION_COLUMNS["summary_updated_at"]),
)


def _asset_table_definition() -> str:
    return ",\n                ".join(
        f"{name} {definition}" for name, definition in ASSET_COLUMN_DEFINITIONS
    )


def initialize(db_path: Path) -> None:
    asset_table_definition = _asset_table_definition()
    with schema_lock(db_path), transaction(db_path) as conn:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS assets (
                {asset_table_definition}
            );

            CREATE TABLE IF NOT EXISTS folders (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                parent_id TEXT REFERENCES folders(id) ON DELETE RESTRICT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS speakers (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                centroid TEXT NOT NULL,
                sample_count INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS speaker_exemplars (
                asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                local_speaker TEXT NOT NULL,
                speaker_id TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
                centroid TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (asset_id, local_speaker)
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                status TEXT NOT NULL,
                stage TEXT,
                error TEXT,
                created_at INTEGER NOT NULL,
                started_at INTEGER,
                finished_at INTEGER,
                progress_total_chunks INTEGER DEFAULT 0,
                progress_done_chunks INTEGER DEFAULT 0,
                progress_failed_chunks INTEGER DEFAULT 0,
                next_retry_at INTEGER,
                run_attempt INTEGER DEFAULT 0,
                claim_owner TEXT,
                claim_expires_at INTEGER
            );

            CREATE TABLE IF NOT EXISTS job_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                level TEXT NOT NULL,
                stage TEXT,
                message TEXT NOT NULL,
                payload TEXT,
                run_attempt INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS asset_cleanup_tasks (
                asset_id TEXT PRIMARY KEY,
                media_path TEXT NOT NULL,
                exports_path TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS upload_sessions (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                total_size INTEGER NOT NULL,
                offset INTEGER NOT NULL DEFAULT 0,
                temp_path TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transcript_chunks (
                asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                start REAL NOT NULL,
                end REAL NOT NULL,
                chunk_start REAL NOT NULL,
                chunk_end REAL NOT NULL,
                speaker TEXT NOT NULL,
                speaker_id TEXT,
                speaker_name TEXT,
                speaker_similarity REAL,
                text TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                error TEXT,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (asset_id, chunk_index)
            );

            CREATE TABLE IF NOT EXISTS asset_visual_events (
                asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                event_index INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                score REAL NOT NULL,
                kind TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (asset_id, event_index)
            );

            CREATE INDEX IF NOT EXISTS idx_assets_created_at ON assets(created_at);
            CREATE INDEX IF NOT EXISTS idx_folders_parent_id ON folders(parent_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_status_created_at ON jobs(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_job_events_asset_created_at
                ON job_events(asset_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_transcript_chunks_asset_index
                ON transcript_chunks(asset_id, chunk_index);
            CREATE INDEX IF NOT EXISTS idx_visual_events_asset_index
                ON asset_visual_events(asset_id, event_index);
            CREATE INDEX IF NOT EXISTS idx_speaker_exemplars_speaker
                ON speaker_exemplars(speaker_id);
            """
        )
        add_missing_columns(conn, "assets", ASSET_MIGRATION_COLUMNS)
        existing_asset_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(assets)").fetchall()
        }
        if "filename" in existing_asset_columns:
            for row in conn.execute(
                "SELECT id, filename FROM assets WHERE recorded_at IS NULL"
            ).fetchall():
                recorded_at = recorded_at_from_filename(row["filename"])
                if recorded_at is not None:
                    conn.execute(
                        "UPDATE assets SET recorded_at = ? WHERE id = ?",
                        (recorded_at, row["id"]),
                    )
        add_missing_columns(
            conn,
            "jobs",
            {
                "progress_total_chunks": "INTEGER DEFAULT 0",
                "progress_done_chunks": "INTEGER DEFAULT 0",
                "progress_failed_chunks": "INTEGER DEFAULT 0",
                "next_retry_at": "INTEGER",
                "run_attempt": "INTEGER DEFAULT 0",
                "claim_owner": "TEXT",
                "claim_expires_at": "INTEGER",
            },
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_assets_parent_folder_id ON assets(parent_folder_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_assets_recorded_at ON assets(recorded_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_processing_claim ON jobs(status, claim_expires_at)"
        )
        add_missing_columns(
            conn,
            "job_events",
            {
                "run_attempt": "INTEGER DEFAULT 0",
            },
        )


def add_missing_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


@contextmanager
def schema_lock(db_path: Path) -> Iterator[None]:
    # SQLite serializes writes, but this lock also serializes schema inspection and ALTER TABLE
    # across worker processes before either transaction starts.
    lock_path = db_path.with_suffix(f"{db_path.suffix}.schema.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
