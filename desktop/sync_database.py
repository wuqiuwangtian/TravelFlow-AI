"""Internal persistent dataset identity and target inspection for source-DB sync.

Boundaries:
- Keeps isolated handoff databases (`backend/scripts/handoff_database.py`) untouched and
  distinct (`kind == "handoff"`).
- Normal application SQLite databases are NOT sync-enabled by default and fail closed until
  explicitly enabled via `enable_source_sync()`.
- Reuses `desktop.runtime.check_database_owner()` and `desktop.runtime.mode()` so ownership
  records (`*.travelflow-owner.json`) and OS/mode boundaries stay authoritative.
- Distinguishes D1 restored copies (`desktop.backup.restore_backup()`) from the original
  sync-enabled database via a paired SQLite record (`sync_dataset_identity`) and a non-SQLite
  per-instance sidecar (`<db>.travelflow-sync-identity.json`) bound to resolved path, mode,
  and secret token digest.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import struct
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.scripts.handoff_database import (
    HANDOFF_APPLICATION_ID,
    validate_handoff_database,
)

from desktop import backup as d1_backup
from desktop.runtime import ROOT, check_database_owner, claim_database_owner, mode

SYNC_IDENTITY_FORMAT = "travelflow-source-sync-identity/1"
SYNC_IDENTITY_TABLE = "sync_dataset_identity"
SIDECAR_SUFFIX = ".travelflow-sync-identity.json"
ENABLE_LOCK_SUFFIX = ".travelflow-sync-enable.lock"
PRE_ENABLE_BACKUP_RECORD_SUFFIX = ".travelflow-pre-sync-backup.json"
PRE_ENABLE_BACKUP_DIR_SUFFIX = ".travelflow-pre-sync-backups"
PRE_ENABLE_BACKUP_RECORD_FORMAT = "travelflow-pre-sync-backup/1"

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}

REQUIRED_NORMAL_APP_TABLES = frozenset(
    {
        "sessions",
        "branches",
        "versions",
        "plans",
        "exchange_operation_receipts",
        "exchange_outbound_operations",
    }
)

SYNC_IDENTITY_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {SYNC_IDENTITY_TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    identity_format TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    database_path TEXT NOT NULL,
    runtime_mode TEXT NOT NULL,
    instance_binding_sha256 TEXT NOT NULL,
    origin_kind TEXT NOT NULL CHECK (origin_kind IN ('source', 'restored_copy')),
    copied_from_dataset_id TEXT,
    activation_state TEXT NOT NULL DEFAULT 'active'
        CHECK (activation_state IN ('pending', 'active')),
    pre_enable_backup_path TEXT,
    pre_enable_backup_sha256 TEXT,
    enabled_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class SyncDatabaseIdentity:
    """Validated read-only identity of a sync-capable SQLite database."""

    db_path: Path
    kind: str  # "handoff" | "source" | "restored_copy"
    dataset_id: str
    copied_from_dataset_id: str | None = None
    enabled_at: str | None = None
    pre_enable_backup_path: str | None = None
    pre_enable_backup_sha256: str | None = None


def sync_identity_sidecar_path(db_path: Path) -> Path:
    """Return the adjacent non-SQLite identity sidecar path for ``db_path``."""
    return db_path.with_name(db_path.name + SIDECAR_SUFFIX)


def sync_enable_lock_path(db_path: Path) -> Path:
    """Return the adjacent lock path serializing concurrent sync enablement."""
    return db_path.with_name(db_path.name + ENABLE_LOCK_SUFFIX)


def pre_enable_backup_record_path(db_path: Path) -> Path:
    """Return the adjacent pointer file recording the verified pre-enable D1 backup."""
    return db_path.with_name(db_path.name + PRE_ENABLE_BACKUP_RECORD_SUFFIX)


def pre_enable_backups_root(db_path: Path) -> Path:
    """Return the default sibling directory holding pre-enable D1 backup packages."""
    return db_path.with_name(db_path.name + PRE_ENABLE_BACKUP_DIR_SUFFIX)


def _safe_str_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[lock_path] = lock
        return lock


@contextmanager
def _sync_enable_lock(db_path: Path, *, timeout: float = 15.0) -> Iterator[None]:
    """Serialize concurrent in-process and cross-process enablement on ``db_path``."""
    lock_path = sync_enable_lock_path(db_path)
    if lock_path.is_symlink():
        raise ValueError("sync_identity_mismatch")
    tlock = _thread_lock_for(lock_path)
    deadline = time.monotonic() + max(0.1, float(timeout))
    if not tlock.acquire(timeout=max(0.1, deadline - time.monotonic())):
        raise TimeoutError("Timed out waiting for sync enablement thread lock")
    handle: Any = None
    try:
        if lock_path.is_symlink():
            raise ValueError("sync_identity_mismatch")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            handle = os.fdopen(fd, "r+b")
        except BaseException:
            os.close(fd)
            raise
        if os.name == "nt":
            import msvcrt

            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"0")
                handle.flush()
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Timed out waiting for sync enablement file lock"
                        ) from None
                    time.sleep(0.01)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Timed out waiting for sync enablement file lock"
                        ) from None
                    time.sleep(0.01)
        _chmod_0600(lock_path)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                with suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with suppress(OSError):
                    fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        if handle is not None:
            handle.close()
        tlock.release()


def _chmod_0600(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)


def _is_backup_snapshot(path: Path) -> bool:
    return path.name.lower() == "snapshot.sqlite" and (path.parent / "manifest.json").exists()


def _application_selection(resolved_db: Path) -> dict[str, Any]:
    return {
        "profile": "application",
        "mode": mode(),
        "project": str(ROOT),
        "backend_cwd": str(ROOT / "backend"),
        "database": str(resolved_db),
    }


def _check_application_owner(resolved_db: Path) -> str | None:
    """Reuse desktop.runtime.check_database_owner; return error message on mismatch."""
    try:
        check_database_owner(_application_selection(resolved_db), missing_ok=True)
    except RuntimeError as exc:
        return str(exc)
    return None


def claim_source_sync_owner(db_path: Path) -> None:
    """Atomically claim or verify ``<db>.travelflow-owner.json`` for source-DB sync.

    Reuses ``desktop.runtime.claim_database_owner`` with the ``application`` profile so that:
    - Same-mode normal application (`application`) and source sync share the same ownership record.
    - Windows native and WSL competing on the same NTFS file only ever observe either an
      unclaimed path or a complete owner record published via atomic ``os.link``.
    """
    resolved = Path(db_path).resolve(strict=True)
    try:
        claim_database_owner(_application_selection(resolved))
    except RuntimeError as exc:
        raise ValueError(f"sync_owner_mismatch: {exc}") from None


def _read_sqlite_header_app_id(resolved_db: Path) -> int | None:
    try:
        with resolved_db.open("rb") as stream:
            header = stream.read(100)
        if len(header) < 72 or header[:16] != b"SQLite format 3\x00":
            return None
        return int.from_bytes(header[68:72], "big")
    except OSError:
        return None


def _read_sidecar(sidecar: Path) -> tuple[dict[str, Any] | None, str | None]:
    if sidecar.is_symlink():
        return None, "sidecar_symlink"
    if not sidecar.exists():
        return None, "sidecar_missing"
    if not sidecar.is_file():
        return None, "sidecar_not_file"
    try:
        raw = sidecar.read_bytes()
        if len(raw) > 8192:
            return None, "sidecar_invalid"
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "sidecar_invalid"
    if not isinstance(parsed, dict):
        return None, "sidecar_invalid"
    return parsed, None


def _stage_sidecar_file(sidecar: Path, payload: dict[str, Any]) -> Path:
    if sidecar.is_symlink():
        raise ValueError("sync_identity_mismatch")
    descriptor, name = tempfile.mkstemp(prefix=sidecar.name + ".", dir=sidecar.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _chmod_0600(temporary)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _read_handoff_dataset_id(resolved_db: Path) -> str:
    with closing(sqlite3.connect(f"{resolved_db.as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        row = db.execute("SELECT dataset_id FROM handoff_trip_meta WHERE id = 1").fetchone()
    if row is None or not isinstance(row["dataset_id"], str) or not row["dataset_id"].strip():
        raise ValueError("invalid_handoff_database")
    return row["dataset_id"].strip()


def _validate_sidecar_against_row(
    resolved_db: Path,
    row: sqlite3.Row,
    sidecar_data: dict[str, Any] | None,
    sidecar_err: str | None,
) -> tuple[str, str | None]:
    """Compare SQLite sync_dataset_identity row against resolved path, mode, and sidecar.

    Returns ``(status, reason)`` where ``status`` is one of:
      - ``"enabled"``: valid active binding for ``resolved_db``.
      - ``"restored_copy"``: SQLite row came from a different database path (e.g. D1 restore).
      - ``"identity_mismatch"``: same path, but sidecar/mode/token/format is missing or invalid.
    """
    if row["identity_format"] != SYNC_IDENTITY_FORMAT:
        return "identity_mismatch", "invalid_identity_format"
    dataset_id = row["dataset_id"]
    db_path_recorded = row["database_path"]
    recorded_mode = row["runtime_mode"]
    token_sha = row["instance_binding_sha256"]
    origin_kind = row["origin_kind"]
    if (
        not isinstance(dataset_id, str)
        or not (1 <= len(dataset_id.strip()) <= 256)
        or not isinstance(db_path_recorded, str)
        or not db_path_recorded
        or not isinstance(recorded_mode, str)
        or not isinstance(token_sha, str)
        or len(token_sha) != 64
        or origin_kind not in ("source", "restored_copy")
    ):
        return "identity_mismatch", "corrupt_identity_row"

    # A different canonical database path always indicates a copied or D1-restored database,
    # even if someone manually copied the sidecar file alongside travel.sqlite.
    if db_path_recorded != str(resolved_db):
        return "restored_copy", "database_path_changed"

    if recorded_mode != mode():
        return "identity_mismatch", "runtime_mode_mismatch"

    if sidecar_err is not None or sidecar_data is None:
        return "identity_mismatch", sidecar_err or "sidecar_missing"

    if sidecar_data.get("identity_format") != SYNC_IDENTITY_FORMAT:
        return "identity_mismatch", "sidecar_format_mismatch"
    if sidecar_data.get("dataset_id") != dataset_id:
        return "identity_mismatch", "sidecar_dataset_mismatch"
    if sidecar_data.get("database") != str(resolved_db):
        return "identity_mismatch", "sidecar_database_mismatch"
    if sidecar_data.get("mode") != mode():
        return "identity_mismatch", "sidecar_mode_mismatch"
    if sidecar_data.get("origin_kind") != origin_kind:
        return "identity_mismatch", "sidecar_origin_mismatch"
    token = sidecar_data.get("instance_binding_token")
    if not isinstance(token, str) or len(token) != 64:
        return "identity_mismatch", "sidecar_token_invalid"
    actual_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not _safe_str_equal(actual_sha, token_sha):
        return "identity_mismatch", "sidecar_token_mismatch"
    return "enabled", None


def _row_activation_state(row: sqlite3.Row) -> str:
    keys = row.keys()
    if "activation_state" not in keys:
        return "active"
    raw = row["activation_state"]
    if raw in ("pending", "active"):
        return str(raw)
    return "invalid"


def _ensure_sync_identity_columns(db: sqlite3.Connection) -> None:
    cols = {row[1] for row in db.execute(f"PRAGMA table_info({SYNC_IDENTITY_TABLE})").fetchall()}
    if not cols:
        return
    if "activation_state" not in cols:
        db.execute(
            f"ALTER TABLE {SYNC_IDENTITY_TABLE} "
            "ADD COLUMN activation_state TEXT NOT NULL DEFAULT 'active'"
        )
    if "pre_enable_backup_path" not in cols:
        db.execute(f"ALTER TABLE {SYNC_IDENTITY_TABLE} ADD COLUMN pre_enable_backup_path TEXT")
    if "pre_enable_backup_sha256" not in cols:
        db.execute(f"ALTER TABLE {SYNC_IDENTITY_TABLE} ADD COLUMN pre_enable_backup_sha256 TEXT")


def _row_backup_info(row: sqlite3.Row) -> dict[str, str] | None:
    keys = row.keys()
    if "pre_enable_backup_path" not in keys or "pre_enable_backup_sha256" not in keys:
        return None
    b_path = row["pre_enable_backup_path"]
    b_sha = row["pre_enable_backup_sha256"]
    if isinstance(b_path, str) and b_path and isinstance(b_sha, str) and len(b_sha) == 64:
        return {"path": b_path, "sha256": b_sha}
    return None


def _committed_content_sha256(db_path: Path, *, immutable: bool = False) -> str:
    """Compute a deterministic SHA-256 digest of all committed user schema and table rows.

    Opens ``db_path`` read-only inside a single ``BEGIN`` snapshot transaction so committed WAL
    frames are always observed and uncommitted transactions are ignored. Excludes internal
    ``sqlite_%`` tables and ``sync_dataset_identity`` so the digest matches between a live
    WAL-mode source database and its D1 ``DELETE``-mode ``snapshot.sqlite``.
    """
    resolved = db_path.resolve(strict=True)
    uri = resolved.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    digest = hashlib.sha256()

    def _feed_bytes(tag: bytes, data: bytes) -> None:
        digest.update(tag)
        digest.update(struct.pack(">Q", len(data)))
        digest.update(data)

    def _feed_val(val: Any) -> None:
        if val is None:
            digest.update(b"N")
        elif isinstance(val, int) and not isinstance(val, bool):
            _feed_bytes(b"I", str(val).encode("ascii"))
        elif isinstance(val, float):
            digest.update(b"F")
            digest.update(struct.pack(">d", val))
        elif isinstance(val, str):
            _feed_bytes(b"S", val.encode("utf-8"))
        elif isinstance(val, (bytes, bytearray, memoryview)):
            _feed_bytes(b"B", bytes(val))
        else:
            _feed_bytes(b"O", repr(val).encode("utf-8"))

    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA busy_timeout=5000")
        if not immutable:
            db.execute("BEGIN")
        try:
            schema_rows = db.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' AND name != ? "
                "ORDER BY type, name, tbl_name, sql",
                (SYNC_IDENTITY_TABLE,),
            ).fetchall()
            _feed_val(len(schema_rows))
            tables: list[str] = []
            for obj_type, name, tbl_name, sql in schema_rows:
                _feed_val(obj_type)
                _feed_val(name)
                _feed_val(tbl_name)
                _feed_val(sql)
                if obj_type == "table":
                    tables.append(str(name))

            for table in sorted(tables):
                quoted = '"' + table.replace('"', '""') + '"'
                cols = db.execute(f"PRAGMA table_info({quoted})").fetchall()
                _feed_val(table)
                _feed_val(len(cols))
                for col in cols:
                    for field in col:
                        _feed_val(field)
                try:
                    cur = db.execute(f"SELECT rowid, * FROM {quoted} ORDER BY rowid")
                except sqlite3.OperationalError:
                    order_cols = ", ".join(str(i) for i in range(1, len(cols) + 1))
                    sql_q = (
                        f"SELECT * FROM {quoted} ORDER BY {order_cols}"
                        if order_cols
                        else f"SELECT * FROM {quoted}"
                    )
                    cur = db.execute(sql_q)
                row_count = 0
                for row in cur:
                    row_count += 1
                    _feed_val(len(row))
                    for val in row:
                        _feed_val(val)
                _feed_val(row_count)
        finally:
            if not immutable and db.in_transaction:
                db.execute("ROLLBACK")
    return digest.hexdigest()


def _read_pre_enable_backup_record(resolved_db: Path) -> tuple[dict[str, Any] | None, str | None]:
    rec_path = pre_enable_backup_record_path(resolved_db)
    if rec_path.is_symlink():
        return None, "backup_record_symlink"
    if not rec_path.exists():
        return None, "backup_record_missing"
    if not rec_path.is_file():
        return None, "backup_record_invalid"
    try:
        raw = rec_path.read_bytes()
        if len(raw) > 8192:
            return None, "backup_record_invalid"
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "backup_record_invalid"
    if not isinstance(parsed, dict):
        return None, "backup_record_invalid"
    if parsed.get("format") != PRE_ENABLE_BACKUP_RECORD_FORMAT:
        return None, "backup_record_format_mismatch"
    if parsed.get("database") != str(resolved_db) or parsed.get("mode") != mode():
        return None, "backup_record_scope_mismatch"
    b_path = parsed.get("backup_path")
    b_sha = parsed.get("sha256")
    c_sha = parsed.get("content_sha256")
    if not isinstance(b_path, str) or not b_path or not isinstance(b_sha, str) or len(b_sha) != 64:
        return None, "backup_record_invalid"
    if not isinstance(c_sha, str) or len(c_sha) != 64:
        return None, "backup_record_missing_content_sha256"
    return parsed, None


def _write_pre_enable_backup_record(rec_path: Path, payload: dict[str, Any]) -> None:
    """Atomically publish `<db>.travelflow-pre-sync-backup.json` via stage + fsync."""
    if rec_path.is_symlink():
        raise ValueError("sync_pre_enable_backup_invalid: 备份记录路径不能是符号链接。")
    descriptor, name = tempfile.mkstemp(prefix=rec_path.name + ".", dir=rec_path.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _chmod_0600(staged)
        try:
            os.link(staged, rec_path)
        except FileExistsError:
            os.replace(staged, rec_path)
    finally:
        staged.unlink(missing_ok=True)


def _verify_recorded_backup(
    backup_path: Path,
    *,
    expected_sha256: str,
    expected_content_sha256: str,
    current_content_sha256: str,
) -> dict[str, Any]:
    verified = d1_backup.verify_backup(backup_path)
    if not _safe_str_equal(str(verified["sha256"]), expected_sha256):
        raise ValueError("备份快照摘要与启用前记录不符。")
    backup_content_sha = _committed_content_sha256(Path(verified["snapshot"]), immutable=True)
    if not _safe_str_equal(backup_content_sha, expected_content_sha256):
        raise ValueError("备份内容摘要与记录不符。")
    if not _safe_str_equal(backup_content_sha, current_content_sha256):
        raise ValueError("backup_stale_for_current_database")
    return {**verified, "content_sha256": backup_content_sha}


def _ensure_pre_enable_backup(
    resolved_db: Path,
    *,
    backup_dir: Path | None,
    db_already_pending: bool,
    pending_backup: dict[str, str] | None,
) -> dict[str, Any]:
    """Ensure a verified D1 pre-enable backup matches the current committed database content.

    - On interrupted retry, reuses a previously recorded backup ONLY AFTER verifying D1
      integrity/SHA-256 AND proving its committed database content matches ``resolved_db``.
    - If ``resolved_db`` was edited or replaced at the same path since the interrupted attempt
      (old backup itself is intact and verified, but its committed content differs from
      ``resolved_db``), preserves the old backup untouched and creates + verifies a brand-new
      D1 backup for the current database.
    - Whenever match cannot be confirmed (unreadable DB content, corrupt/missing-digest backup
      record, missing/tampered recorded backup, or creation/verification error), fails closed
      and leaves the database unenabled.
    """
    rec_path = pre_enable_backup_record_path(resolved_db)
    if rec_path.is_symlink():
        raise ValueError("sync_pre_enable_backup_invalid: 备份记录路径不能是符号链接。")

    try:
        current_content_sha = _committed_content_sha256(resolved_db, immutable=False)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ValueError(
            f"sync_pre_enable_backup_failed: 无法读取当前原库已提交内容摘要（{exc}）。"
        ) from None

    # 1. Check any previously recorded pre-enable backup (from SQLite pending row or pointer file).
    recorded, rec_err = _read_pre_enable_backup_record(resolved_db)
    if rec_err not in (None, "backup_record_missing"):
        raise ValueError(
            "sync_pre_enable_backup_invalid: "
            f"启用前备份记录无效或缺少内容摘要，无法确认与当前库一致（{rec_err}）。"
        )

    cand_path_str: str | None = None
    cand_sha: str | None = None
    cand_content_sha: str | None = None
    cand_created_at: str | None = None
    if pending_backup is not None:
        cand_path_str = pending_backup["path"]
        cand_sha = pending_backup["sha256"]
        if (
            recorded is not None
            and recorded.get("backup_path") == cand_path_str
            and _safe_str_equal(str(recorded.get("sha256", "")), cand_sha)
        ):
            cand_content_sha = str(recorded["content_sha256"])
            cand_created_at = recorded.get("created_at")
        else:
            raise ValueError(
                "sync_pre_enable_backup_invalid: "
                "启用前备份记录与待完成状态不匹配，无法确认可恢复备份。"
            )
    elif recorded is not None:
        cand_path_str = str(recorded["backup_path"])
        cand_sha = str(recorded["sha256"])
        cand_content_sha = str(recorded["content_sha256"])
        cand_created_at = recorded.get("created_at")

    if cand_path_str is not None and cand_sha is not None and cand_content_sha is not None:
        cand_path = Path(cand_path_str)
        try:
            verified = _verify_recorded_backup(
                cand_path,
                expected_sha256=cand_sha,
                expected_content_sha256=cand_content_sha,
                current_content_sha256=current_content_sha,
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            if str(exc) != "backup_stale_for_current_database":
                raise ValueError(f"sync_pre_enable_backup_invalid: {exc}") from None
            if backup_dir is not None:
                try:
                    if Path(backup_dir).resolve() == cand_path.resolve():
                        raise ValueError(
                            "sync_pre_enable_backup_failed: 已有备份不对应当前原库内容，"
                            "已保留旧备份；请为当前库指定新的备份目录。"
                        ) from None
                except OSError:
                    pass
            # Old backup is intact and verified, and we positively confirmed the current DB's
            # committed content changed (edited or swapped at the same path): preserve the old
            # backup untouched and create + verify a brand-new D1 backup below.
        else:
            if backup_dir is not None:
                target_raw = Path(backup_dir)
                if target_raw.is_symlink():
                    raise ValueError("sync_pre_enable_backup_failed: 备份目标路径不能是符号链接。")
                if target_raw.exists() and target_raw.resolve() != Path(verified["path"]):
                    raise ValueError(
                        "sync_pre_enable_backup_failed: 目标已存在，请为本次操作选择一个新的目录。"
                    )
            return {
                "path": str(verified["path"]),
                "sha256": str(verified["sha256"]),
                "content_sha256": str(verified["content_sha256"]),
                "size": int(verified["size"]),
                "created_at": cand_created_at or datetime.now(UTC).isoformat(),
                "created": False,
                "reused": True,
            }
    elif db_already_pending:
        raise ValueError(
            "sync_pre_enable_backup_invalid: 启用前备份记录缺失或已损坏，无法确认可恢复备份。"
        )

    # 2. Allocate a brand-new, never-existing target directory and create + verify D1 backup.
    if backup_dir is not None:
        target = Path(backup_dir)
        if target.is_symlink():
            raise ValueError("sync_pre_enable_backup_failed: 备份目标路径不能是符号链接。")
        if target.exists():
            raise ValueError(
                "sync_pre_enable_backup_failed: 目标已存在，请为本次操作选择一个新的目录。"
            )
        if not target.parent.is_dir():
            raise ValueError("sync_pre_enable_backup_failed: 备份父目录不存在。")
    else:
        root = pre_enable_backups_root(resolved_db)
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            raise ValueError("sync_pre_enable_backup_failed: 默认备份目录异常。")
        root.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        target = root / f"pre-sync-{stamp}-{secrets.token_hex(4)}"
        while target.exists():
            target = root / f"pre-sync-{stamp}-{secrets.token_hex(4)}"

    try:
        created = d1_backup.create_backup(resolved_db, target)
        verified = d1_backup.verify_backup(Path(created["path"]))
        backup_content_sha = _committed_content_sha256(Path(verified["snapshot"]), immutable=True)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ValueError(f"sync_pre_enable_backup_failed: {exc}") from None

    if not _safe_str_equal(str(verified["sha256"]), str(created["sha256"])):
        raise ValueError("sync_pre_enable_backup_failed: 备份创建后校验摘要不一致。")

    created_at = datetime.now(UTC).isoformat()
    pointer = {
        "format": PRE_ENABLE_BACKUP_RECORD_FORMAT,
        "database": str(resolved_db),
        "mode": mode(),
        "backup_path": str(verified["path"]),
        "sha256": str(verified["sha256"]),
        "content_sha256": backup_content_sha,
        "size": int(verified["size"]),
        "created_at": created_at,
    }
    try:
        _write_pre_enable_backup_record(rec_path, pointer)
    except OSError as exc:
        raise ValueError(f"sync_pre_enable_backup_failed: 无法记录备份位置（{exc}）。") from None

    return {
        "path": str(verified["path"]),
        "sha256": str(verified["sha256"]),
        "content_sha256": backup_content_sha,
        "size": int(verified["size"]),
        "created_at": created_at,
        "created": True,
        "reused": False,
    }


def inspect_sync_database(db_path: Path) -> dict[str, Any]:
    """Read-only inspection of a SQLite database's sync identity and eligibility.

    Never creates WAL/SHM files for non-SQLite or unvalidated files and never mutates the DB.
    """
    raw = Path(db_path)
    if raw.is_symlink() or not raw.is_file():
        return {
            "status": "invalid",
            "kind": "invalid",
            "enabled": False,
            "reason": "missing_or_symlink",
            "database": str(raw),
            "dataset_id": None,
        }
    resolved = raw.resolve(strict=True)
    if _is_backup_snapshot(resolved):
        return {
            "status": "invalid",
            "kind": "invalid",
            "enabled": False,
            "reason": "backup_snapshot_must_be_restored",
            "database": str(resolved),
            "dataset_id": None,
        }

    app_id = _read_sqlite_header_app_id(resolved)
    if app_id is None:
        return {
            "status": "invalid",
            "kind": "invalid",
            "enabled": False,
            "reason": "not_sqlite_database",
            "database": str(resolved),
            "dataset_id": None,
        }

    # 1. Isolated handoff database path (preserved intact).
    if app_id == HANDOFF_APPLICATION_ID:
        try:
            validated = validate_handoff_database(resolved)
            dataset_id = _read_handoff_dataset_id(validated)
        except (OSError, ValueError, sqlite3.Error):
            return {
                "status": "invalid",
                "kind": "invalid",
                "enabled": False,
                "reason": "invalid_handoff_database",
                "database": str(resolved),
                "dataset_id": None,
            }
        return {
            "status": "enabled",
            "kind": "handoff",
            "enabled": True,
            "reason": None,
            "database": str(validated),
            "dataset_id": dataset_id,
            "copied_from_dataset_id": None,
            "copied_from_database": None,
        }

    # 2. Reuse desktop.runtime owner check before accepting any normal-app database.
    owner_err = _check_application_owner(resolved)
    if owner_err is not None:
        return {
            "status": "owner_mismatch",
            "kind": "owner_mismatch",
            "enabled": False,
            "reason": owner_err,
            "database": str(resolved),
            "dataset_id": None,
        }

    # 3. Read-only SQLite schema & sync_dataset_identity inspection.
    try:
        with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=5000")
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "handoff_trip_meta" in tables:
                return {
                    "status": "invalid",
                    "kind": "invalid",
                    "enabled": False,
                    "reason": "invalid_handoff_database",
                    "database": str(resolved),
                    "dataset_id": None,
                }
            if not (tables >= REQUIRED_NORMAL_APP_TABLES):
                return {
                    "status": "invalid",
                    "kind": "invalid",
                    "enabled": False,
                    "reason": "missing_required_tables",
                    "database": str(resolved),
                    "dataset_id": None,
                }
            row = (
                db.execute(f"SELECT * FROM {SYNC_IDENTITY_TABLE} WHERE id = 1").fetchone()
                if SYNC_IDENTITY_TABLE in tables
                else None
            )
    except sqlite3.Error:
        return {
            "status": "invalid",
            "kind": "invalid",
            "enabled": False,
            "reason": "sqlite_read_error",
            "database": str(resolved),
            "dataset_id": None,
        }

    sidecar = sync_identity_sidecar_path(resolved)
    sidecar_data, sidecar_err = _read_sidecar(sidecar)

    if row is None:
        if sidecar_err != "sidecar_missing":
            return {
                "status": "identity_mismatch",
                "kind": "identity_mismatch",
                "enabled": False,
                "reason": "orphan_identity_sidecar",
                "database": str(resolved),
                "dataset_id": None,
            }
        return {
            "status": "unenabled",
            "kind": "unenabled",
            "enabled": False,
            "reason": "sync_not_enabled",
            "database": str(resolved),
            "dataset_id": None,
            "copied_from_dataset_id": None,
            "copied_from_database": None,
        }

    status, reason = _validate_sidecar_against_row(resolved, row, sidecar_data, sidecar_err)
    activation_state = _row_activation_state(row)
    if activation_state == "invalid":
        return {
            "status": "identity_mismatch",
            "kind": "identity_mismatch",
            "enabled": False,
            "reason": "invalid_activation_state",
            "database": str(resolved),
            "dataset_id": None,
            "copied_from_dataset_id": row["copied_from_dataset_id"],
            "copied_from_database": str(row["database_path"]),
        }
    if status == "restored_copy":
        return {
            "status": "restored_copy",
            "kind": "restored_copy",
            "enabled": False,
            "reason": reason,
            "database": str(resolved),
            "dataset_id": None,
            "copied_from_dataset_id": str(row["dataset_id"]),
            "copied_from_database": str(row["database_path"]),
        }
    if activation_state == "pending":
        return {
            "status": "enable_incomplete",
            "kind": str(row["origin_kind"]),
            "enabled": False,
            "reason": "sync_enable_incomplete",
            "database": str(resolved),
            "dataset_id": None,
            "pending_dataset_id": str(row["dataset_id"]),
            "copied_from_dataset_id": row["copied_from_dataset_id"],
            "copied_from_database": None,
            "pre_enable_backup": _row_backup_info(row),
        }
    if status == "enabled":
        return {
            "status": "enabled",
            "kind": str(row["origin_kind"]),
            "enabled": True,
            "reason": None,
            "database": str(resolved),
            "dataset_id": str(row["dataset_id"]),
            "copied_from_dataset_id": row["copied_from_dataset_id"],
            "copied_from_database": None,
            "pre_enable_backup": _row_backup_info(row),
            "enabled_at": str(row["enabled_at"]),
            "updated_at": str(row["updated_at"]),
        }
    return {
        "status": "identity_mismatch",
        "kind": "identity_mismatch",
        "enabled": False,
        "reason": reason,
        "database": str(resolved),
        "dataset_id": None,
        "copied_from_dataset_id": row["copied_from_dataset_id"],
        "copied_from_database": str(row["database_path"]),
    }


def validate_sync_database(db_path: Path, *, allow_source: bool = False) -> SyncDatabaseIdentity:
    """Validate that ``db_path`` is allowed for sync and return its authoritative dataset identity.

    When ``allow_source=False`` (default for the existing isolated-trip console path), strictly
    enforces `validate_handoff_database(db_path)` so behavior is 100% preserved.
    When ``allow_source=True`` (explicit internal source-sync entry), accepts either an isolated
    handoff DB or an explicitly enabled normal-app source / restored-copy DB, and fails closed
    on unenabled DBs, incomplete enablements, unenabled D1 restored copies, owner mismatches,
    and identity tampering.
    """
    if not allow_source:
        resolved = validate_handoff_database(Path(db_path))
        return SyncDatabaseIdentity(
            db_path=resolved,
            kind="handoff",
            dataset_id=_read_handoff_dataset_id(resolved),
        )

    info = inspect_sync_database(Path(db_path))
    if info["status"] == "enabled":
        backup_info = info.get("pre_enable_backup") or {}
        return SyncDatabaseIdentity(
            db_path=Path(info["database"]),
            kind=str(info["kind"]),
            dataset_id=str(info["dataset_id"]),
            copied_from_dataset_id=info.get("copied_from_dataset_id"),
            enabled_at=info.get("enabled_at"),
            pre_enable_backup_path=backup_info.get("path"),
            pre_enable_backup_sha256=backup_info.get("sha256"),
        )
    if info["status"] == "unenabled":
        raise ValueError("sync_not_enabled")
    if info["status"] == "enable_incomplete":
        if info["kind"] == "restored_copy":
            raise ValueError("sync_restored_copy_not_enabled")
        raise ValueError("sync_not_enabled")
    if info["status"] == "restored_copy":
        raise ValueError("sync_restored_copy_not_enabled")
    if info["status"] == "owner_mismatch":
        reason = info.get("reason") or "database owner mismatch"
        raise ValueError(f"sync_owner_mismatch: {reason}")
    if info["status"] == "identity_mismatch":
        raise ValueError("sync_identity_mismatch")
    raise ValueError("invalid_sync_database")


def enable_source_sync(
    db_path: Path,
    *,
    allow_restored_copy: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    """Explicitly enable persistent sync dataset identity on a normal-application SQLite DB.

    Creates and verifies a D1 pre-enable backup before mutating the database on first enablement:
    - Uses a cross-process/thread lock and two-phase activation (`pending` -> sidecar -> `active`).
    - First enablement creates and verifies a D1 backup via `desktop.backup.create_backup` and
      `desktop.backup.verify_backup` BEFORE writing `sync_dataset_identity`. If backup creation
      or verification fails, the database stays unenabled.
    - Idempotent on an already-active source DB (or already-active restored copy): returns
      the exact existing ``dataset_id`` and existing ``pre_enable_backup`` (`reused=True`)
      without overwriting or recreating backups.
    - Crash-safe on initial enablement: if a write failure or process exit interrupts a first
      enablement after backup succeeds or while `activation_state == 'pending'`, validation stays
      fail-closed (`sync_not_enabled` / `sync_restored_copy_not_enabled`) and retrying (including
      concurrent retries) reuses the verified pre-enable backup and converges to one active
      ``dataset_id``.
    - Strict post-activation tamper check: once `activation_state == 'active'`, deleting or
      tampering with the sidecar fails closed with ``sync_identity_mismatch`` on both validation
      and `enable_source_sync`.
    - Detects D1 restored copies (``status == "restored_copy"``): requires explicit
      ``allow_restored_copy=True`` and ALWAYS allocates a brand-new ``dataset_id`` distinct from
      the original database's dataset identity.
    """
    pre = inspect_sync_database(Path(db_path))
    if pre["kind"] == "handoff":
        raise ValueError("cannot_enable_handoff_as_source")
    if pre["status"] == "owner_mismatch":
        reason = pre.get("reason") or "database owner mismatch"
        raise ValueError(f"sync_owner_mismatch: {reason}")
    if pre["status"] == "invalid":
        raise ValueError("invalid_sync_database")

    resolved = Path(pre["database"])
    sidecar = sync_identity_sidecar_path(resolved)

    with _sync_enable_lock(resolved):
        info = inspect_sync_database(resolved)
        status = info["status"]

        if info["kind"] == "handoff":
            raise ValueError("cannot_enable_handoff_as_source")
        if status == "owner_mismatch":
            reason = info.get("reason") or "database owner mismatch"
            raise ValueError(f"sync_owner_mismatch: {reason}")
        if status == "identity_mismatch":
            raise ValueError("sync_identity_mismatch")
        if status == "invalid":
            raise ValueError("invalid_sync_database")
        if status == "restored_copy" and not allow_restored_copy:
            raise ValueError("sync_restored_copy_requires_explicit_confirm")
        if (
            status == "enable_incomplete"
            and info["kind"] == "restored_copy"
            and not allow_restored_copy
        ):
            raise ValueError("sync_restored_copy_requires_explicit_confirm")

        # Atomically claim or verify `<db>.travelflow-owner.json` BEFORE backup or SQLite write
        # so simultaneous Windows native vs WSL starters fail closed before mutating the database.
        claim_source_sync_owner(resolved)

        if status == "enabled":
            existing_backup = info.get("pre_enable_backup")
            if existing_backup is not None:
                existing_backup = {**existing_backup, "created": False, "reused": True}
            return {
                **info,
                "pre_enable_backup": existing_backup,
                "created": False,
                "reused": True,
            }

        # Pre-enable D1 backup protection: create + verify (or reuse intact recorded backup on
        # interrupted retry) strictly BEFORE mutating SQLite `sync_dataset_identity`.
        backup_result = _ensure_pre_enable_backup(
            resolved,
            backup_dir=backup_dir,
            db_already_pending=(status == "enable_incomplete"),
            pending_backup=info.get("pre_enable_backup") if status == "enable_incomplete" else None,
        )
        backup_path_str = str(backup_result["path"])
        backup_sha_str = str(backup_result["sha256"])

        copied_from_dataset_id = info.get("copied_from_dataset_id")
        origin_kind = (
            "restored_copy"
            if (status == "restored_copy" or info["kind"] == "restored_copy")
            else "source"
        )
        now_iso = datetime.now(UTC).isoformat()

        # Phase 1: Establish or inspect the durable `pending` record inside SQLite.
        need_sidecar_write = True
        sidecar_payload: dict[str, Any] | None = None
        dataset_id: str

        with closing(sqlite3.connect(resolved, isolation_level=None, timeout=5.0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                tables = {
                    row[0]
                    for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
                }
                if not (tables >= REQUIRED_NORMAL_APP_TABLES) or "handoff_trip_meta" in tables:
                    db.execute("ROLLBACK")
                    raise ValueError("invalid_sync_database")

                if SYNC_IDENTITY_TABLE in tables:
                    _ensure_sync_identity_columns(db)
                    existing_row = db.execute(
                        f"SELECT * FROM {SYNC_IDENTITY_TABLE} WHERE id = 1"
                    ).fetchone()
                else:
                    existing_row = None

                if existing_row is not None:
                    cur_sidecar, cur_err = _read_sidecar(sidecar)
                    cur_status, _ = _validate_sidecar_against_row(
                        resolved, existing_row, cur_sidecar, cur_err
                    )
                    cur_act = _row_activation_state(existing_row)
                    if cur_act == "active":
                        if cur_status == "enabled":
                            db.execute("ROLLBACK")
                            row_b = _row_backup_info(existing_row)
                            return {
                                "status": "enabled",
                                "kind": str(existing_row["origin_kind"]),
                                "enabled": True,
                                "reason": None,
                                "database": str(resolved),
                                "dataset_id": str(existing_row["dataset_id"]),
                                "copied_from_dataset_id": existing_row["copied_from_dataset_id"],
                                "copied_from_database": None,
                                "pre_enable_backup": (
                                    {**row_b, "created": False, "reused": True}
                                    if row_b is not None
                                    else None
                                ),
                                "enabled_at": str(existing_row["enabled_at"]),
                                "updated_at": str(existing_row["updated_at"]),
                                "created": False,
                                "reused": True,
                            }
                        if cur_status == "restored_copy":
                            if not allow_restored_copy:
                                db.execute("ROLLBACK")
                                raise ValueError("sync_restored_copy_requires_explicit_confirm")
                            copied_from_dataset_id = str(existing_row["dataset_id"])
                            origin_kind = "restored_copy"
                        else:
                            db.execute("ROLLBACK")
                            raise ValueError("sync_identity_mismatch")
                    elif cur_act == "pending":
                        if cur_err == "sidecar_symlink":
                            db.execute("ROLLBACK")
                            raise ValueError("sync_identity_mismatch")
                        if cur_status == "restored_copy":
                            if not allow_restored_copy:
                                db.execute("ROLLBACK")
                                raise ValueError("sync_restored_copy_requires_explicit_confirm")
                            copied_from_dataset_id = str(existing_row["dataset_id"])
                            origin_kind = "restored_copy"
                        elif cur_status == "enabled" and not backup_result["created"]:
                            # Previous attempt finished Phase 2 (sidecar written) before failing
                            # Phase 3, and the same backup was reused: finalize immediately!
                            dataset_id = str(existing_row["dataset_id"])
                            origin_kind = str(existing_row["origin_kind"])
                            copied_from_dataset_id = existing_row["copied_from_dataset_id"]
                            need_sidecar_write = False
                            db.execute("ROLLBACK")
                        else:
                            # Previous attempt failed before Phase 2 finished: preserve the pending
                            # dataset_id and rotate binding token to rewrite the sidecar cleanly.
                            dataset_id = str(existing_row["dataset_id"])
                            origin_kind = str(existing_row["origin_kind"])
                            copied_from_dataset_id = existing_row["copied_from_dataset_id"]
                            if origin_kind == "restored_copy" and not allow_restored_copy:
                                db.execute("ROLLBACK")
                                raise ValueError("sync_restored_copy_requires_explicit_confirm")
                            binding_token = secrets.token_hex(32)
                            binding_sha256 = hashlib.sha256(
                                binding_token.encode("utf-8")
                            ).hexdigest()
                            enabled_at = str(existing_row["enabled_at"])
                            db.execute(
                                f"UPDATE {SYNC_IDENTITY_TABLE} "
                                "SET runtime_mode = ?, instance_binding_sha256 = ?, "
                                "pre_enable_backup_path = ?, "
                                "pre_enable_backup_sha256 = ?, "
                                "updated_at = ? "
                                "WHERE id = 1 AND activation_state = 'pending'",
                                (
                                    mode(),
                                    binding_sha256,
                                    backup_path_str,
                                    backup_sha_str,
                                    now_iso,
                                ),
                            )
                            db.execute("COMMIT")
                            sidecar_payload = {
                                "identity_format": SYNC_IDENTITY_FORMAT,
                                "dataset_id": dataset_id,
                                "database": str(resolved),
                                "mode": mode(),
                                "instance_binding_token": binding_token,
                                "origin_kind": origin_kind,
                                "copied_from_dataset_id": copied_from_dataset_id,
                                "pre_enable_backup_path": backup_path_str,
                                "pre_enable_backup_sha256": backup_sha_str,
                                "enabled_at": enabled_at,
                            }
                    else:
                        db.execute("ROLLBACK")
                        raise ValueError("sync_identity_mismatch")

                if need_sidecar_write and sidecar_payload is None:
                    # Brand-new enablement (fresh normal-app DB or explicitly confirmed D1 copy).
                    dataset_id = f"ds-{secrets.token_hex(16)}"
                    while copied_from_dataset_id is not None and _safe_str_equal(
                        dataset_id, copied_from_dataset_id
                    ):
                        dataset_id = f"ds-{secrets.token_hex(16)}"
                    binding_token = secrets.token_hex(32)
                    binding_sha256 = hashlib.sha256(binding_token.encode("utf-8")).hexdigest()
                    db.execute(SYNC_IDENTITY_SCHEMA)
                    _ensure_sync_identity_columns(db)
                    db.execute(
                        f"INSERT OR REPLACE INTO {SYNC_IDENTITY_TABLE}("
                        "id, identity_format, dataset_id, database_path, runtime_mode, "
                        "instance_binding_sha256, origin_kind, copied_from_dataset_id, "
                        "activation_state, pre_enable_backup_path, pre_enable_backup_sha256, "
                        "enabled_at, updated_at"
                        ") VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                        (
                            SYNC_IDENTITY_FORMAT,
                            dataset_id,
                            str(resolved),
                            mode(),
                            binding_sha256,
                            origin_kind,
                            copied_from_dataset_id,
                            backup_path_str,
                            backup_sha_str,
                            now_iso,
                            now_iso,
                        ),
                    )
                    db.execute("COMMIT")
                    sidecar_payload = {
                        "identity_format": SYNC_IDENTITY_FORMAT,
                        "dataset_id": dataset_id,
                        "database": str(resolved),
                        "mode": mode(),
                        "instance_binding_token": binding_token,
                        "origin_kind": origin_kind,
                        "copied_from_dataset_id": copied_from_dataset_id,
                        "pre_enable_backup_path": backup_path_str,
                        "pre_enable_backup_sha256": backup_sha_str,
                        "enabled_at": now_iso,
                    }
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

        # Phase 2: Atomically publish the sidecar file while SQLite is still `pending`.
        if need_sidecar_write:
            assert sidecar_payload is not None
            staged = _stage_sidecar_file(sidecar, sidecar_payload)
            try:
                os.replace(staged, sidecar)
            except BaseException:
                staged.unlink(missing_ok=True)
                raise

        # Phase 3: Finalize `activation_state = 'active'` ONLY AFTER the sidecar is durable.
        with closing(sqlite3.connect(resolved, isolation_level=None, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    f"UPDATE {SYNC_IDENTITY_TABLE} "
                    "SET activation_state = 'active', updated_at = ? "
                    "WHERE id = 1 AND dataset_id = ? AND activation_state = 'pending'",
                    (datetime.now(UTC).isoformat(), dataset_id),
                )
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

        verified = inspect_sync_database(resolved)
        if verified["status"] != "enabled" or not _safe_str_equal(
            str(verified["dataset_id"]), dataset_id
        ):
            raise RuntimeError("Failed to verify persisted sync dataset identity")
        return {
            **verified,
            "pre_enable_backup": backup_result,
            "created": True,
            "reused": False,
        }


def list_sync_targets(db_path: Path, *, allow_source: bool = False) -> dict[str, Any]:
    """Read-only list of non-archived trips and branches with head revisions on a sync DB."""
    identity = validate_sync_database(Path(db_path), allow_source=allow_source)
    with closing(
        sqlite3.connect(f"{identity.db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA busy_timeout=5000")
        sessions = db.execute(
            "SELECT id, title FROM sessions WHERE archived = 0 ORDER BY created_at, id"
        ).fetchall()
        trips: list[dict[str, Any]] = []
        for sess in sessions:
            travel_id = str(sess["id"])
            branch_rows = db.execute(
                "SELECT id, title, is_primary FROM branches "
                "WHERE session_id = ? ORDER BY is_primary DESC, created_at, id",
                (travel_id,),
            ).fetchall()
            branches: list[dict[str, Any]] = []
            for br in branch_rows:
                branch_id = str(br["id"])
                head = db.execute(
                    "SELECT v.id, v.seq, p.itinerary FROM versions v "
                    "JOIN plans p ON p.version_id = v.id "
                    "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                    (branch_id,),
                ).fetchone()
                if head is None:
                    continue
                itinerary_obj = json.loads(head["itinerary"] or "{}")
                expenses = (
                    itinerary_obj.get("expenses") if isinstance(itinerary_obj, dict) else []
                ) or []
                days = (itinerary_obj.get("days") if isinstance(itinerary_obj, dict) else []) or []
                branches.append(
                    {
                        "branch_id": branch_id,
                        "title": str(br["title"]),
                        "is_primary": bool(br["is_primary"]),
                        "head_revision_id": str(head["id"]),
                        "revision_seq": int(head["seq"]),
                        "expense_count": len(expenses),
                        "paid_cents": sum(int(item.get("amount_cents", 0)) for item in expenses),
                        "day_count": len(days),
                    }
                )
            if branches:
                trips.append(
                    {
                        "travel_id": travel_id,
                        "title": str(sess["title"]),
                        "branches": branches,
                    }
                )
    return {
        "database": str(identity.db_path),
        "kind": identity.kind,
        "dataset_id": identity.dataset_id,
        "copied_from_dataset_id": identity.copied_from_dataset_id,
        "trips": trips,
    }


def validate_sync_target(
    db_path: Path,
    *,
    travel_id: str,
    branch_id: str,
    allow_source: bool = False,
) -> dict[str, Any]:
    """Verify that ``(travel_id, branch_id)`` is an active, non-archived target on ``db_path``."""
    listing = list_sync_targets(Path(db_path), allow_source=allow_source)
    for trip in listing["trips"]:
        if trip["travel_id"] == travel_id:
            for branch in trip["branches"]:
                if branch["branch_id"] == branch_id:
                    return {
                        "database": listing["database"],
                        "kind": listing["kind"],
                        "dataset_id": listing["dataset_id"],
                        "travel_id": trip["travel_id"],
                        "travel_title": trip["title"],
                        "branch_id": branch["branch_id"],
                        "branch_title": branch["title"],
                        "is_primary": branch["is_primary"],
                        "head_revision_id": branch["head_revision_id"],
                        "revision_seq": branch["revision_seq"],
                    }
    raise ValueError("sync_target_unavailable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Read-only inspection of sync database identity")
    p_inspect.add_argument("--database", type=Path, required=True)

    p_enable = sub.add_parser(
        "enable", help="Explicitly enable persistent sync dataset identity on a normal-app DB"
    )
    p_enable.add_argument("--database", type=Path, required=True)
    p_enable.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Optional explicit new directory for the pre-enable D1 backup package",
    )
    p_enable.add_argument(
        "--allow-restored-copy",
        action="store_true",
        help="Explicitly confirm allocating a new distinct dataset_id on a D1 restored copy",
    )

    p_targets = sub.add_parser("targets", help="List available trips and branches on a sync DB")
    p_targets.add_argument("--database", type=Path, required=True)
    p_targets.add_argument("--allow-source", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            result = inspect_sync_database(args.database)
        elif args.command == "enable":
            result = enable_source_sync(
                args.database,
                allow_restored_copy=bool(args.allow_restored_copy),
                backup_dir=args.backup_dir,
            )
        else:
            result = list_sync_targets(args.database, allow_source=bool(args.allow_source))
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
