"""Read-only identification of isolated exchange trip databases."""

import sqlite3
from contextlib import closing
from pathlib import Path

HANDOFF_FORMAT = "travelflow-p3-trip-handoff/0-draft"
HANDOFF_APPLICATION_ID = 0x54465033  # 'TFP3'
HANDOFF_REQUIRED_TABLES = frozenset(
    {
        "handoff_trip_meta",
        "sessions",
        "branches",
        "versions",
        "plans",
        "exchange_operation_receipts",
    }
)


def validate_handoff_database(db_path: Path) -> Path:
    """Read-only verification that db_path is an isolated handoff copy created by init-trip."""
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("invalid_handoff_database")
    resolved = db_path.resolve(strict=True)
    # Opening even a read-only SQLite connection can create WAL/SHM files.
    # init-trip stamps and closes this database before handing it to callers.
    with resolved.open("rb") as stream:
        stream.seek(68)  # SQLite database header: four-byte big-endian application_id.
        if stream.read(4) != HANDOFF_APPLICATION_ID.to_bytes(4, "big"):
            raise ValueError("invalid_handoff_database")
    try:
        with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id != HANDOFF_APPLICATION_ID:
                raise ValueError("invalid_handoff_database")
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if not tables >= HANDOFF_REQUIRED_TABLES:
                raise ValueError("invalid_handoff_database")
            meta = db.execute(
                "SELECT handoff_format, fixture_database_sha256 FROM handoff_trip_meta WHERE id = 1"
            ).fetchone()
            if (
                meta is None
                or meta["handoff_format"] != HANDOFF_FORMAT
                or not isinstance(meta["fixture_database_sha256"], str)
                or len(meta["fixture_database_sha256"]) != 64
            ):
                raise ValueError("invalid_handoff_database")
    except sqlite3.Error:
        raise ValueError("invalid_handoff_database") from None
    return resolved
