"""Foreground LAN pairing prototype with TLS 1.2+/1.3 cert pinning, mutual SAS, and revocation.

Boundaries:
- Runs strictly in the foreground with explicit start and stop (no background daemon).
- Uses only fictional trip data (from desktop/tests/fixtures/d1/expected.json); never opens
  personal databases or .env.
- Separates the LAN HTTPS listener (/health, /pair/request, /pair/complete, /trip/fictional)
  from the loopback-only 127.0.0.1 control endpoint (/control/* authenticated by a 0600
  per-run X-Control-Token).
- Uses standard OpenSSL ECDSA P-256 X.509 certificates, TLS 1.2+/1.3, SHA-256 certificate
  pinning, HMAC-SHA256 6-digit mutual SAS confirmation, and SHA-256 hashed 256-bit device tokens.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import hmac
import http.client
import inspect
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from desktop.outbound_status import (
    classify_outbound_corrections,
    has_existing_source_device_history,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FICTIONAL_EXPECTED_JSON = REPO_ROOT / "desktop" / "tests" / "fixtures" / "d1" / "expected.json"
PROTOCOL_VERSION = "travelflow-lan-pairing/0-draft"
DEFAULT_PAIRING_TTL_SECONDS = 120
SCOPE_VERSION_V1 = "0.1.0-candidate.1"
SCOPE_VERSION_V2 = "0.1.0-candidate.2"
SUPPORTED_SCOPE_VERSIONS = frozenset({SCOPE_VERSION_V1, SCOPE_VERSION_V2})
GRANT_VERSION_RE = re.compile(r"^gv-[0-9a-f]{12}-[1-9][0-9]*$")
LEGACY_MAX_RAW_BODY_BYTES = 65536
EXCHANGE_MAX_RAW_BODY_BYTES = 131072
OVERSIZE_REJECT_MAX_DRAIN_BYTES = 262144
OVERSIZE_REJECT_MAX_WAIT_SECONDS = 0.5
OVERSIZE_REJECT_CHUNK_BYTES = 16384
EXPENSE_CREATE_VERSION_V020 = "0.2.0-candidate.2"

PAIRING_SCHEMA = """
CREATE TABLE IF NOT EXISTS paired_devices (
    device_id TEXT PRIMARY KEY,
    device_name TEXT NOT NULL,
    token_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    paired_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS grant_version_state (
    paired_device_id TEXT PRIMARY KEY,
    last_grant_seq INTEGER NOT NULL DEFAULT 0,
    epoch_token TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_exchange_grants (
    paired_device_id TEXT PRIMARY KEY REFERENCES paired_devices(device_id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL,
    source_device_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    can_write INTEGER NOT NULL DEFAULT 1,
    can_lookup_receipt INTEGER NOT NULL DEFAULT 1,
    can_read_expense_snapshot INTEGER NOT NULL DEFAULT 0,
    can_read_itinerary_snapshot INTEGER NOT NULL DEFAULT 0,
    grant_version TEXT NOT NULL DEFAULT '',
    granted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_exchange_grant_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paired_device_id TEXT NOT NULL,
    device_name TEXT NOT NULL DEFAULT '',
    dataset_id TEXT NOT NULL,
    source_device_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    grant_version TEXT NOT NULL DEFAULT '',
    granted_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    end_reason TEXT NOT NULL CHECK (end_reason IN ('revoked', 'repaired', 'rebound'))
);
"""


def _find_openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\Git\mingw64\bin\openssl.exe",
        ):
            if Path(candidate).is_file():
                return candidate
    raise RuntimeError("openssl executable not found in PATH")


def _chmod_0600(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)


def _safe_str_equal(left: str, right: str) -> bool:
    """Constant-time equality supporting arbitrary UTF-8 (including non-ASCII) strings."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def ensure_tls_identity(state_dir: Path, san_ips: list[str]) -> tuple[Path, Path, str]:
    """Ensure a persistent ECDSA P-256 self-signed cert/key pair and return its DER SHA-256."""
    state_dir.mkdir(parents=True, exist_ok=True)
    cert_path = state_dir / "server.crt"
    key_path = state_dir / "server.key"
    if not (cert_path.is_file() and key_path.is_file()):
        ips = sorted({"127.0.0.1", *(ip for ip in san_ips if ip and ip != "0.0.0.0")})
        san_entries = ",".join(f"IP:{ip}" for ip in ips)
        ext_cfg = state_dir / "openssl-san.cnf"
        ext_cfg.write_text(
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_req\n"
            "prompt = no\n"
            "[dn]\n"
            "CN = TravelFlow-LAN-Pairing-Prototype\n"
            "[v3_req]\n"
            "basicConstraints = CA:FALSE\n"
            "keyUsage = digitalSignature, keyEncipherment\n"
            "extendedKeyUsage = serverAuth\n"
            f"subjectAltName = {san_entries}\n",
            encoding="utf-8",
        )
        openssl = _find_openssl()
        proc = subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "30",
                "-nodes",
                "-config",
                str(ext_cfg),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"openssl cert generation failed: {proc.stderr.strip()}")
        _chmod_0600(key_path)

    der_bytes = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
    cert_sha256 = hashlib.sha256(der_bytes).hexdigest()
    return cert_path, key_path, cert_sha256


def compute_sas_code(
    *,
    pairing_code: str,
    cert_sha256: str,
    pairing_session_id: str,
    device_id: str,
    client_nonce: str,
    server_nonce: str,
) -> str:
    """Derive a 6-digit mutual Short Authentication String using HMAC-SHA256."""
    msg = "|".join((cert_sha256, pairing_session_id, device_id, client_nonce, server_nonce)).encode(
        "utf-8"
    )
    digest = hmac.new(pairing_code.encode("utf-8"), msg, hashlib.sha256).digest()
    num = int.from_bytes(digest[:4], "big") % 1_000_000
    return f"{num:06d}"


def _load_fictional_trip() -> dict[str, Any]:
    expected = json.loads(FICTIONAL_EXPECTED_JSON.read_bytes().decode("utf-8"))
    return {
        "fictional_only": True,
        "travel_id": expected["session"],
        "title": expected["title"],
        "main_branch_id": expected["main_branch"],
        "head_revision_id": expected["main_versions"][-1],
        "sample_expense_amount_cents": expected["amount_cents"],
    }


class PairingStore:
    """Isolated SQLite store for paired and revoked devices (stores token SHA-256 only)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(PAIRING_SCHEMA)
            cols = {
                row[1] for row in db.execute("PRAGMA table_info(device_exchange_grants)").fetchall()
            }
            if "can_read_expense_snapshot" not in cols:
                # Legacy grants default to snapshot-read OFF until explicitly granted.
                db.execute(
                    "ALTER TABLE device_exchange_grants "
                    "ADD COLUMN can_read_expense_snapshot INTEGER NOT NULL DEFAULT 0"
                )
            if "can_read_itinerary_snapshot" not in cols:
                # Legacy grants default to itinerary-snapshot-read OFF until explicitly granted.
                db.execute(
                    "ALTER TABLE device_exchange_grants "
                    "ADD COLUMN can_read_itinerary_snapshot INTEGER NOT NULL DEFAULT 0"
                )
            if "grant_version" not in cols:
                db.execute(
                    "ALTER TABLE device_exchange_grants "
                    "ADD COLUMN grant_version TEXT NOT NULL DEFAULT ''"
                )
            # Backfill stable monotonic grant_version for any legacy rows missing one.
            db.execute("BEGIN IMMEDIATE")
            legacy_rows = db.execute(
                "SELECT paired_device_id FROM device_exchange_grants WHERE grant_version = ''"
            ).fetchall()
            for legacy_row in legacy_rows:
                gv = self._allocate_next_grant_version(db, str(legacy_row[0]))
                db.execute(
                    "UPDATE device_exchange_grants SET grant_version = ? "
                    "WHERE paired_device_id = ? AND grant_version = ''",
                    (gv, str(legacy_row[0])),
                )
            db.execute("COMMIT")
        _chmod_0600(self.db_path)

    @staticmethod
    def _allocate_next_grant_version(db: sqlite3.Connection, paired_device_id: str) -> str:
        """Allocate a strictly monotonic per-device grant_version inside an open transaction.

        grant_version_state is intentionally NOT cascaded on device_exchange_grants deletion so
        A -> B -> A rebinds and revoke -> re-pair -> re-authorize cycles never reuse a version.
        """
        row = db.execute(
            "SELECT last_grant_seq, epoch_token FROM grant_version_state "
            "WHERE paired_device_id = ?",
            (paired_device_id,),
        ).fetchone()
        if row is None:
            epoch_token = secrets.token_hex(6)
            next_seq = 1
            db.execute(
                "INSERT INTO grant_version_state(paired_device_id, last_grant_seq, epoch_token) "
                "VALUES (?, ?, ?)",
                (paired_device_id, next_seq, epoch_token),
            )
        else:
            next_seq = int(row[0]) + 1
            epoch_token = str(row[1])
            db.execute(
                "UPDATE grant_version_state SET last_grant_seq = ? WHERE paired_device_id = ?",
                (next_seq, paired_device_id),
            )
        return f"gv-{epoch_token}-{next_seq}"

    @staticmethod
    def _archive_device_grant(
        db: sqlite3.Connection,
        paired_device_id: str,
        *,
        ended_at: str,
        end_reason: str,
    ) -> None:
        """Archive the active grant row (if any) into device_exchange_grant_history."""
        row = db.execute(
            "SELECT g.paired_device_id, COALESCE(d.device_name, '') AS device_name, "
            "       g.dataset_id, g.source_device_id, g.travel_id, g.branch_id, "
            "       g.grant_version, g.granted_at "
            "FROM device_exchange_grants g "
            "LEFT JOIN paired_devices d ON d.device_id = g.paired_device_id "
            "WHERE g.paired_device_id = ?",
            (paired_device_id,),
        ).fetchone()
        if row is None:
            return
        db.execute(
            "INSERT INTO device_exchange_grant_history("
            "paired_device_id, device_name, dataset_id, source_device_id, "
            "travel_id, branch_id, grant_version, granted_at, ended_at, end_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(row[0]),
                str(row[1]),
                str(row[2]),
                str(row[3]),
                str(row[4]),
                str(row[5]),
                str(row[6]),
                str(row[7]),
                ended_at,
                end_reason,
            ),
        )

    def save_paired_device(self, device_id: str, device_name: str, token_sha256: str) -> None:
        now = datetime.now(UTC).isoformat()
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            self._archive_device_grant(db, device_id, ended_at=now, end_reason="repaired")
            db.execute(
                "INSERT INTO paired_devices(device_id, device_name, token_sha256, status, "
                "paired_at, revoked_at) VALUES (?, ?, ?, 'active', ?, NULL) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                "device_name = excluded.device_name, token_sha256 = excluded.token_sha256, "
                "status = 'active', paired_at = excluded.paired_at, revoked_at = NULL",
                (device_id, device_name, token_sha256, now),
            )
            db.execute(
                "DELETE FROM device_exchange_grants WHERE paired_device_id = ?", (device_id,)
            )
            db.execute("COMMIT")

    def revoke_device(self, device_id: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "UPDATE paired_devices SET status = 'revoked', revoked_at = ? "
                "WHERE device_id = ? AND status = 'active'",
                (now, device_id),
            )
            if cur.rowcount > 0:
                self._archive_device_grant(db, device_id, ended_at=now, end_reason="revoked")
            db.execute(
                "DELETE FROM device_exchange_grants WHERE paired_device_id = ?", (device_id,)
            )
            db.execute("COMMIT")
            return cur.rowcount > 0

    def verify_bearer(self, device_id: str, raw_token: str) -> str:
        """Return 'active', 'revoked', or 'unauthorized' using constant-time hash comparison."""
        token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT token_sha256, status FROM paired_devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
        if row is None:
            return "unauthorized"
        if row["status"] == "revoked":
            return "revoked"
        if not hmac.compare_digest(str(row["token_sha256"]), token_sha):
            return "unauthorized"
        return "active"

    def list_devices(self) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT device_id, device_name, status, paired_at, revoked_at "
                "FROM paired_devices ORDER BY paired_at, device_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def bind_exchange_grant(
        self,
        *,
        paired_device_id: str,
        dataset_id: str,
        source_device_id: str,
        travel_id: str,
        branch_id: str,
        can_write: bool = True,
        can_lookup_receipt: bool = True,
        can_read_expense_snapshot: bool = False,
        can_read_itinerary_snapshot: bool = False,
        trip_db: Path | None = None,
    ) -> dict[str, Any] | None:
        """Bind an active paired device to its authorized business identity and trip branch."""
        now = datetime.now(UTC).isoformat()
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            dev = db.execute(
                "SELECT status FROM paired_devices WHERE device_id = ?", (paired_device_id,)
            ).fetchone()
            if dev is None or dev["status"] != "active":
                db.execute("ROLLBACK")
                return None
            # Reject binding a business source_device_id that belongs to a different active or
            # previously revoked paired device so newly paired devices never inherit old patches.
            conflict_active = db.execute(
                "SELECT paired_device_id FROM device_exchange_grants "
                "WHERE dataset_id = ? AND source_device_id = ? AND paired_device_id != ? LIMIT 1",
                (dataset_id, source_device_id, paired_device_id),
            ).fetchone()
            conflict_hist = db.execute(
                "SELECT paired_device_id FROM device_exchange_grant_history "
                "WHERE dataset_id = ? AND source_device_id = ? AND paired_device_id != ? LIMIT 1",
                (dataset_id, source_device_id, paired_device_id),
            ).fetchone()
            if conflict_active is not None or conflict_hist is not None:
                db.execute("ROLLBACK")
                raise SourceDeviceAlreadyBoundError("source_device_already_bound")

            # Upgraded legacy-revoked guard: if trip_db ALREADY has received receipts or outbound
            # corrections for (dataset_id, source_device_id) and THIS paired_device_id has no
            # active or historical ownership record for it, fail closed so a newly paired device
            # can never hijack unmapped/legacy-revoked outbound corrections.
            if trip_db is not None:
                own_active = db.execute(
                    "SELECT 1 FROM device_exchange_grants "
                    "WHERE paired_device_id = ? AND dataset_id = ? AND source_device_id = ? "
                    "LIMIT 1",
                    (paired_device_id, dataset_id, source_device_id),
                ).fetchone()
                own_hist = db.execute(
                    "SELECT 1 FROM device_exchange_grant_history "
                    "WHERE paired_device_id = ? AND dataset_id = ? AND source_device_id = ? "
                    "LIMIT 1",
                    (paired_device_id, dataset_id, source_device_id),
                ).fetchone()
                if (
                    own_active is None
                    and own_hist is None
                    and has_existing_source_device_history(
                        trip_db,
                        dataset_id=dataset_id,
                        source_device_id=source_device_id,
                    )
                ):
                    db.execute("ROLLBACK")
                    raise SourceDeviceAlreadyBoundError("source_device_already_bound")

            prior = db.execute(
                "SELECT dataset_id, source_device_id, travel_id, branch_id "
                "FROM device_exchange_grants WHERE paired_device_id = ?",
                (paired_device_id,),
            ).fetchone()
            if prior is not None and (
                str(prior["dataset_id"]) != dataset_id
                or str(prior["source_device_id"]) != source_device_id
                or str(prior["travel_id"]) != travel_id
                or str(prior["branch_id"]) != branch_id
            ):
                self._archive_device_grant(db, paired_device_id, ended_at=now, end_reason="rebound")
            grant_version = self._allocate_next_grant_version(db, paired_device_id)
            db.execute(
                "INSERT INTO device_exchange_grants("
                "paired_device_id, dataset_id, source_device_id, travel_id, branch_id, "
                "can_write, can_lookup_receipt, can_read_expense_snapshot, "
                "can_read_itinerary_snapshot, grant_version, granted_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(paired_device_id) DO UPDATE SET "
                "dataset_id = excluded.dataset_id, "
                "source_device_id = excluded.source_device_id, "
                "travel_id = excluded.travel_id, "
                "branch_id = excluded.branch_id, "
                "can_write = excluded.can_write, "
                "can_lookup_receipt = excluded.can_lookup_receipt, "
                "can_read_expense_snapshot = excluded.can_read_expense_snapshot, "
                "can_read_itinerary_snapshot = excluded.can_read_itinerary_snapshot, "
                "grant_version = excluded.grant_version, "
                "granted_at = excluded.granted_at",
                (
                    paired_device_id,
                    dataset_id,
                    source_device_id,
                    travel_id,
                    branch_id,
                    1 if can_write else 0,
                    1 if can_lookup_receipt else 0,
                    1 if can_read_expense_snapshot else 0,
                    1 if can_read_itinerary_snapshot else 0,
                    grant_version,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM device_exchange_grants WHERE paired_device_id = ?",
                (paired_device_id,),
            ).fetchone()
            db.execute("COMMIT")
            return dict(row) if row is not None else None

    def set_snapshot_read_permission(
        self, paired_device_id: str, *, allow: bool
    ) -> dict[str, Any] | None:
        """Explicitly grant or revoke independent full-branch snapshot read on an active grant."""
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM device_exchange_grants g "
                "JOIN paired_devices d ON d.device_id = g.paired_device_id "
                "WHERE g.paired_device_id = ? AND d.status = 'active'",
                (paired_device_id,),
            ).fetchone()
            if exists is None:
                db.execute("ROLLBACK")
                return None
            grant_version = self._allocate_next_grant_version(db, paired_device_id)
            db.execute(
                "UPDATE device_exchange_grants "
                "SET can_read_expense_snapshot = ?, grant_version = ? "
                "WHERE paired_device_id = ?",
                (1 if allow else 0, grant_version, paired_device_id),
            )
            row = db.execute(
                "SELECT * FROM device_exchange_grants WHERE paired_device_id = ?",
                (paired_device_id,),
            ).fetchone()
            db.execute("COMMIT")
            return dict(row) if row is not None else None

    def set_itinerary_snapshot_permission(
        self, paired_device_id: str, *, allow: bool
    ) -> dict[str, Any] | None:
        """Explicitly grant or revoke independent day-by-day itinerary read on an active grant."""
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM device_exchange_grants g "
                "JOIN paired_devices d ON d.device_id = g.paired_device_id "
                "WHERE g.paired_device_id = ? AND d.status = 'active'",
                (paired_device_id,),
            ).fetchone()
            if exists is None:
                db.execute("ROLLBACK")
                return None
            grant_version = self._allocate_next_grant_version(db, paired_device_id)
            db.execute(
                "UPDATE device_exchange_grants "
                "SET can_read_itinerary_snapshot = ?, grant_version = ? "
                "WHERE paired_device_id = ?",
                (1 if allow else 0, grant_version, paired_device_id),
            )
            row = db.execute(
                "SELECT * FROM device_exchange_grants WHERE paired_device_id = ?",
                (paired_device_id,),
            ).fetchone()
            db.execute("COMMIT")
            return dict(row) if row is not None else None

    def get_exchange_grant(self, paired_device_id: str, token: str) -> dict[str, Any] | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT g.*, d.token_sha256 FROM device_exchange_grants g "
                "JOIN paired_devices d ON d.device_id = g.paired_device_id "
                "WHERE g.paired_device_id = ? AND d.status = 'active'",
                (paired_device_id,),
            ).fetchone()
        if row is None:
            return None
        grant = dict(row)
        if not hmac.compare_digest(
            grant.pop("token_sha256"), hashlib.sha256(token.encode()).hexdigest()
        ):
            return None
        return grant

    def list_exchange_grants(self) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM device_exchange_grants ORDER BY granted_at, paired_device_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_exchange_grant_history(self) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT id, paired_device_id, device_name, dataset_id, source_device_id, "
                "       travel_id, branch_id, grant_version, granted_at, ended_at, end_reason "
                "FROM device_exchange_grant_history ORDER BY ended_at, id"
            ).fetchall()
        return [dict(r) for r in rows]


class SourceDeviceAlreadyBoundError(ValueError):
    """Raised when a different paired device tries to claim an existing/revoked source ID."""


class _DropReplyAfterCommit(Exception):
    """Internal signal to drop the HTTPS connection after atomic SQLite commit."""


class StateDirAlreadyLocked(RuntimeError):
    """Raised when another pairing server instance already holds the state_dir lock."""


class ExchangeOperationTimeout(TimeoutError):
    """Raised when an HTTP handler times out waiting for an in-flight async exchange tx."""


class ExchangeOperationCancelled(RuntimeError):
    """Raised when an in-flight async exchange tx is cancelled during graceful shutdown."""


class ExchangeBridgeClosing(RuntimeError):
    """Raised when a new exchange op arrives after bridge shutdown has closed intake."""


class DeviceExchangeBusy(TimeoutError):
    """Raised when waiting for a device's exclusive exchange gate times out."""


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val) or val <= 0:
        return default
    return val


def _build_env_before_commit_hook() -> Callable[[str], Awaitable[None]] | None:
    """Optional test-only async file-gate pre-commit pause hook for subprocess verification."""
    raw_dir = os.environ.get("TRAVELFLOW_TEST_EXCHANGE_PAUSE_DIR", "").strip()
    if not raw_dir:
        return None
    pause_dir = Path(raw_dir)
    if pause_dir.is_symlink() or not pause_dir.is_dir():
        return None

    async def _file_gate_hook(kind: str) -> None:
        arm_path = pause_dir / "arm.json"
        if arm_path.is_symlink() or not arm_path.is_file():
            return
        try:
            arm_cfg = json.loads(arm_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        expected_kind = arm_cfg.get("kind") if isinstance(arm_cfg, dict) else None
        if expected_kind not in ("*", kind):
            return
        with suppress(FileNotFoundError):
            arm_path.unlink()
        entered_path = pause_dir / "entered.json"
        if not entered_path.is_symlink():
            entered_path.write_text(
                json.dumps(
                    {"kind": kind, "pid": os.getpid(), "ts": time.time()},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
        release_path = pause_dir / "release.flag"
        try:
            while not release_path.exists():
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            cancelled_path = pause_dir / "cancelled.json"
            if not cancelled_path.is_symlink():
                with suppress(OSError):
                    cancelled_path.write_text(
                        json.dumps(
                            {"kind": kind, "pid": os.getpid(), "ts": time.time()},
                            ensure_ascii=False,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
            raise
        released_path = pause_dir / "released.json"
        if not released_path.is_symlink():
            with suppress(OSError):
                released_path.write_text(
                    json.dumps(
                        {"kind": kind, "pid": os.getpid(), "ts": time.time()},
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )

    return _file_gate_hook


class _StateDirLock:
    """Cross-process exclusive non-blocking lock guarding one pairing state directory."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle: Any = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.is_symlink():
            raise StateDirAlreadyLocked(f"配对状态目录锁路径不能是符号链接：{self.lock_path}")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            raise StateDirAlreadyLocked(
                f"无法打开配对状态目录锁文件：{self.lock_path} ({exc})"
            ) from exc
        try:
            handle = os.fdopen(fd, "r+b")
        except BaseException:
            os.close(fd)
            raise
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise StateDirAlreadyLocked(
                        f"配对状态目录已有正在运行的同步服务实例：{self.lock_path.parent}"
                    ) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise StateDirAlreadyLocked(
                        f"配对状态目录已有正在运行的同步服务实例：{self.lock_path.parent}"
                    ) from exc
            _chmod_0600(self.lock_path)
            self._handle = handle
        except BaseException:
            handle.close()
            raise

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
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
            handle.close()

    def is_held(self) -> bool:
        return self._handle is not None


class _DeviceExchangeGate:
    """Thread-agnostic per-device exclusive lease serializing business tx and grant mutations.

    A lease acquired by a LAN HTTP thread is transferred to the async business coroutine on
    the bridge event loop and is ONLY released inside the coroutine's ``finally:`` block after
    its SQLite transaction has actually committed or rolled back. Even if the HTTP thread
    times out waiting for the future, no rebind or revoke can complete prematurely.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._conds: dict[str, threading.Condition] = {}
        self._idle_cond = threading.Condition(self._guard)
        self._busy: dict[str, bool] = {}

    def _get_cond(self, device_id: str) -> threading.Condition:
        cond = self._conds.get(device_id)
        if cond is None:
            cond = threading.Condition(self._guard)
            self._conds[device_id] = cond
        return cond

    def acquire(self, device_id: str, *, timeout: float | None = None) -> bool:
        with self._guard:
            cond = self._get_cond(device_id)
            if not self._busy.get(device_id, False):
                self._busy[device_id] = True
                return True
            deadline = None if timeout is None else (time.monotonic() + max(0.0, timeout))
            while self._busy.get(device_id, False):
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    cond.wait(timeout=remaining)
                else:
                    cond.wait()
            self._busy[device_id] = True
            return True

    def release(self, device_id: str) -> None:
        with self._guard:
            cond = self._get_cond(device_id)
            self._busy[device_id] = False
            cond.notify(1)
            if not any(self._busy.values()):
                self._idle_cond.notify_all()

    def active_devices(self) -> list[str]:
        with self._guard:
            return sorted(dev for dev, busy in self._busy.items() if busy)

    def wait_all_idle(self, *, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else (time.monotonic() + max(0.0, timeout))
        with self._guard:
            while any(self._busy.values()):
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._idle_cond.wait(timeout=remaining)
                else:
                    self._idle_cond.wait()
            return True


class _TripExchangeBridge:
    """Async bridge executing real 0.1.0 receive/lookup against a validated sync trip DB."""

    def __init__(
        self,
        trip_db: Path,
        *,
        allow_source_sync: bool = False,
        enable_expense_create_v020: bool = False,
        op_timeout: float = 30.0,
        shutdown_drain_timeout: float = 5.0,
        cancel_wait_timeout: float = 10.0,
        before_commit_hook: Callable[[str], Any] | None = None,
        after_commit_hook: Callable[[str, str], Any] | None = None,
    ) -> None:
        backend_root = REPO_ROOT / "backend"
        scripts_root = backend_root / "scripts"
        for p in (str(REPO_ROOT), str(backend_root), str(scripts_root)):
            if p not in sys.path:
                sys.path.insert(0, p)

        from exchange_trip_handoff import (  # type: ignore[import-not-found]
            _OfflineNoopLLM,
            _OfflineNoopSearch,
        )

        from desktop.sync_database import claim_source_sync_owner, validate_sync_database

        self.db_identity = validate_sync_database(trip_db, allow_source=allow_source_sync)
        if allow_source_sync and self.db_identity.kind in ("source", "restored_copy"):
            claim_source_sync_owner(self.db_identity.db_path)
        self.trip_db = self.db_identity.db_path
        self.dataset_id = self.db_identity.dataset_id
        self.database_kind = self.db_identity.kind
        self.enable_expense_create_v020 = bool(enable_expense_create_v020)
        self.op_timeout = float(op_timeout)
        self.shutdown_drain_timeout = max(0.0, float(shutdown_drain_timeout))
        self.cancel_wait_timeout = max(0.05, float(cancel_wait_timeout))
        self.before_commit_hook = before_commit_hook
        self.after_commit_hook = after_commit_hook
        self._noop_llm_cls = _OfflineNoopLLM
        self._noop_search_cls = _OfflineNoopSearch
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._conn: Any = None
        self._store: Any = None
        self._cp_cm: Any = None
        self._graph: Any = None
        self._submit_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._inflight: dict[asyncio.Task[Any], dict[str, Any]] = {}
        self._cancel_requested: set[asyncio.Task[Any]] = set()
        self._outcomes: list[dict[str, Any]] = []
        self.last_shutdown_summary: dict[str, Any] | None = None
        self._fault_lock = threading.Lock()
        self._fault_once: str | None = None
        asyncio.run_coroutine_threadsafe(self._open(), self._loop).result(timeout=15.0)

    def has_inflight(self) -> bool:
        return bool(self._inflight)

    def is_loop_closed(self) -> bool:
        return self._loop.is_closed()

    def current_summary(self) -> dict[str, Any]:
        return {
            "completed": [],
            "cancelled_tasks": [],
            "cancelled_rolled_back": [],
            "cancelled_after_commit": [],
            "cancelled_no_tx": [],
            "rolled_back_transactions": [],
            "failed": [],
            "outcomes": list(self._outcomes),
            "inflight_remaining": len(self._inflight),
            "in_transaction": bool(self._conn is not None and self._conn.in_transaction),
        }

    async def _invoke_before_commit_hook(self, kind: str) -> None:
        hook = self.before_commit_hook
        if hook is None:
            return
        if inspect.iscoroutinefunction(hook):
            await hook(kind)
            return
        res = await asyncio.to_thread(hook, kind)
        if inspect.isawaitable(res):
            await res

    async def _invoke_after_commit_hook(self, kind: str, version_id: str) -> None:
        hook = self.after_commit_hook
        if hook is None:
            return
        if inspect.iscoroutinefunction(hook):
            await hook(kind, version_id)
            return
        res = await asyncio.to_thread(hook, kind, version_id)
        if inspect.isawaitable(res):
            await res

    def _run_with_lease(
        self,
        coro_factory: Callable[[], Awaitable[dict[str, Any]]],
        *,
        kind: str = "exchange_op",
        tx_tracker: dict[str, Any] | None = None,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Run an async exchange op, releasing ``on_complete`` strictly AFTER tx commit/rollback."""
        tracker = (
            tx_tracker
            if tx_tracker is not None
            else {"tx_status": "none", "version_id": None, "checkpoint_updated": False}
        )

        async def _wrapped() -> dict[str, Any]:
            task = asyncio.current_task()
            if task is not None:
                self._inflight[task] = {"kind": kind, "tx_tracker": tracker}
            try:
                res = await coro_factory()
                entry: dict[str, Any] = {
                    "kind": kind,
                    "task_status": "completed",
                    "tx_status": str(tracker.get("tx_status", "none")),
                    "outcome": "completed",
                    "ok": bool(res.get("ok")),
                    "checkpoint_updated": bool(tracker.get("checkpoint_updated", False)),
                }
                if tracker.get("version_id") is not None:
                    entry["version_id"] = tracker["version_id"]
                self._outcomes.append(entry)
                return res
            except asyncio.CancelledError:
                tx_status = str(tracker.get("tx_status", "none"))
                if tx_status == "committed":
                    outcome = "cancelled_after_commit"
                elif tx_status == "rolled_back":
                    outcome = "cancelled_rolled_back"
                else:
                    outcome = "cancelled_no_tx"
                entry = {
                    "kind": kind,
                    "task_status": "cancelled",
                    "tx_status": tx_status,
                    "outcome": outcome,
                    "checkpoint_updated": bool(tracker.get("checkpoint_updated", False)),
                }
                if tracker.get("version_id") is not None:
                    entry["version_id"] = tracker["version_id"]
                self._outcomes.append(entry)
                raise
            except BaseException as exc:
                tx_status = str(tracker.get("tx_status", "none"))
                if tx_status == "committed":
                    outcome = "failed_after_commit"
                elif tx_status == "rolled_back":
                    outcome = "failed_rolled_back"
                else:
                    outcome = "failed"
                entry = {
                    "kind": kind,
                    "task_status": "failed",
                    "tx_status": tx_status,
                    "outcome": outcome,
                    "error": type(exc).__name__,
                    "checkpoint_updated": bool(tracker.get("checkpoint_updated", False)),
                }
                if tracker.get("version_id") is not None:
                    entry["version_id"] = tracker["version_id"]
                self._outcomes.append(entry)
                raise
            finally:
                if task is not None:
                    self._inflight.pop(task, None)
                    self._cancel_requested.discard(task)
                if on_complete is not None:
                    on_complete()

        with self._submit_lock:
            if self._closing or self._closed:
                if on_complete is not None:
                    on_complete()
                raise ExchangeBridgeClosing("exchange bridge is shutting down")
            try:
                fut = asyncio.run_coroutine_threadsafe(_wrapped(), self._loop)
            except BaseException:
                if on_complete is not None:
                    on_complete()
                raise
        try:
            return fut.result(timeout=self.op_timeout)
        except TimeoutError as exc:
            raise ExchangeOperationTimeout("exchange operation timed out") from exc
        except concurrent.futures.CancelledError as exc:
            raise ExchangeOperationCancelled(
                "exchange operation cancelled during graceful shutdown"
            ) from exc

    async def _open(self) -> None:
        from app.agents.checkpoint import open_checkpointer  # type: ignore[import-not-found]
        from app.agents.graph import build_graph  # type: ignore[import-not-found]
        from app.core.config import Settings  # type: ignore[import-not-found]
        from app.storage.database import create_connection  # type: ignore[import-not-found]
        from app.storage.session_store import SessionStore  # type: ignore[import-not-found]

        self._conn = await create_connection(self.trip_db)
        self._store = SessionStore(self._conn)
        self._cp_cm = open_checkpointer(self.trip_db)
        checkpointer = await self._cp_cm.__aenter__()
        settings = Settings(_env_file=None, amap_api_key=None)
        self._graph = build_graph(
            self._noop_llm_cls(),
            self._noop_search_cls(),
            settings=settings,
            checkpointer=checkpointer,
        )

    async def _drain_inflight(
        self, *, grace_timeout: float, cancel_timeout: float
    ) -> dict[str, Any]:
        pending = [t for t in list(self._inflight) if not t.done()]
        completed_during_drain: list[str] = []
        cancelled_tasks: list[str] = []
        cancelled_rolled_back: list[str] = []
        cancelled_after_commit: list[str] = []
        cancelled_no_tx: list[str] = []
        rolled_back_transactions: list[str] = []
        failed_during_drain: list[str] = []

        def _classify(task: asyncio.Task[Any], meta: dict[str, Any]) -> None:
            kind = str(meta.get("kind", "exchange_op"))
            tracker = meta.get("tx_tracker") or {}
            tx_status = str(tracker.get("tx_status", "none"))
            if tx_status == "rolled_back":
                rolled_back_transactions.append(kind)
            if task.cancelled():
                cancelled_tasks.append(kind)
                if tx_status == "committed":
                    cancelled_after_commit.append(kind)
                elif tx_status == "rolled_back":
                    cancelled_rolled_back.append(kind)
                else:
                    cancelled_no_tx.append(kind)
            elif task.exception() is not None:
                failed_during_drain.append(kind)
            else:
                completed_during_drain.append(kind)

        if pending:
            task_meta = {
                t: self._inflight.get(t, {"kind": "exchange_op", "tx_tracker": {}}) for t in pending
            }
            done, not_done = await asyncio.wait(pending, timeout=max(0.0, grace_timeout))
            for t in done:
                _classify(t, task_meta[t])
            if not_done:
                for t in not_done:
                    if t not in self._cancel_requested:
                        self._cancel_requested.add(t)
                        t.cancel()
                done2, still_not_done = await asyncio.wait(
                    not_done, timeout=max(0.05, cancel_timeout)
                )
                for t in done2:
                    _classify(t, task_meta[t])
                if still_not_done:
                    raise RuntimeError(
                        f"{len(still_not_done)} in-flight exchange task(s) did not terminate "
                        "after cancellation"
                    )
        if self._conn is not None and self._conn.in_transaction:
            await self._conn.execute("ROLLBACK")
        return {
            "completed": completed_during_drain,
            "cancelled_tasks": cancelled_tasks,
            "cancelled_rolled_back": cancelled_rolled_back,
            "cancelled_after_commit": cancelled_after_commit,
            "cancelled_no_tx": cancelled_no_tx,
            "rolled_back_transactions": rolled_back_transactions,
            "failed": failed_during_drain,
            "outcomes": list(self._outcomes),
            "inflight_remaining": len(self._inflight),
            "in_transaction": bool(self._conn is not None and self._conn.in_transaction),
        }

    def drain_inflight(
        self, *, grace_timeout: float | None = None, cancel_timeout: float | None = None
    ) -> dict[str, Any]:
        grace = self.shutdown_drain_timeout if grace_timeout is None else max(0.0, grace_timeout)
        cancel_wait = (
            self.cancel_wait_timeout if cancel_timeout is None else max(0.05, cancel_timeout)
        )
        return asyncio.run_coroutine_threadsafe(
            self._drain_inflight(grace_timeout=grace, cancel_timeout=cancel_wait), self._loop
        ).result(timeout=grace + cancel_wait + 10.0)

    async def _close(self) -> dict[str, Any]:
        summary = await self._drain_inflight(
            grace_timeout=0.0, cancel_timeout=self.cancel_wait_timeout
        )
        if self._inflight:
            raise RuntimeError(
                f"exchange bridge still has {len(self._inflight)} in-flight task(s) before close"
            )
        if self._cp_cm is not None:
            await self._cp_cm.__aexit__(None, None, None)
            self._cp_cm = None
        if self._conn is not None:
            if self._conn.in_transaction:
                await self._conn.execute("ROLLBACK")
            await self._conn.close()
            self._conn = None
        summary["in_transaction"] = False
        summary["inflight_remaining"] = len(self._inflight)
        return summary

    def close(self) -> dict[str, Any]:
        with self._submit_lock:
            if self._closed:
                return self.last_shutdown_summary or {}
            self._closing = True
        summary = asyncio.run_coroutine_threadsafe(self._close(), self._loop).result(
            timeout=self.cancel_wait_timeout + 15.0
        )
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10.0)
        if self._thread.is_alive():
            raise RuntimeError("exchange bridge event loop thread did not exit before close")
        self._loop.close()
        with self._submit_lock:
            self._closed = True
            self.last_shutdown_summary = summary
        return summary

    def arm_fault_once(self, fault: str | None) -> None:
        with self._fault_lock:
            self._fault_once = fault

    def _consume_fault(self) -> str | None:
        with self._fault_lock:
            fault = self._fault_once
            self._fault_once = None
            return fault

    def receive_expense_create(
        self,
        raw_bytes: bytes,
        grant: dict[str, Any],
        *,
        version_headers: list[str] | None = None,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from app.services.exchange_receive import (  # type: ignore[import-not-found]
            ExchangeReceiveScope,
            receive_expense_create,
        )

        scope = ExchangeReceiveScope(
            dataset_id=str(grant["dataset_id"]),
            authorized_devices=frozenset({str(grant["source_device_id"])}),
            authorized_targets=frozenset({(str(grant["travel_id"]), str(grant["branch_id"]))}),
            can_write=bool(grant["can_write"]),
            can_lookup_receipt=bool(grant["can_lookup_receipt"]),
        )
        fault = self._consume_fault()
        tx_tracker: dict[str, Any] = {
            "tx_status": "none",
            "version_id": None,
            "checkpoint_updated": False,
        }

        def _mark_committed(version_id: str) -> None:
            tx_tracker["tx_status"] = "committed"
            tx_tracker["version_id"] = version_id

        def _mark_rolled_back() -> None:
            tx_tracker["tx_status"] = "rolled_back"

        async def _after_commit(version_id: str) -> None:
            tx_tracker["tx_status"] = "committed"
            tx_tracker["version_id"] = version_id
            if self.after_commit_hook is not None:
                await self._invoke_after_commit_hook("expense_create_after_commit", version_id)
            if fault == "after_commit_before_reply":
                raise _DropReplyAfterCommit("simulated HTTPS reply loss after commit")

        async def _op() -> dict[str, Any]:
            res = await receive_expense_create(
                self._store,
                raw_bytes,
                scope=scope,
                graph=self._graph,
                version_headers=version_headers,
                allow_v020_candidate=self.enable_expense_create_v020,
                on_before_commit=(
                    (lambda: self._invoke_before_commit_hook("expense_create"))
                    if self.before_commit_hook is not None
                    else None
                ),
                on_after_commit_before_reply=(
                    _after_commit
                    if (self.after_commit_hook is not None or fault == "after_commit_before_reply")
                    else None
                ),
                on_tx_committed=_mark_committed,
                on_tx_rolled_back=_mark_rolled_back,
            )
            if res.get("ok") and res.get("state") == "committed":
                tx_tracker["checkpoint_updated"] = True
            return res

        return self._run_with_lease(
            _op, kind="expense_create", tx_tracker=tx_tracker, on_complete=on_complete
        )

    def lookup_receipt(
        self,
        raw_bytes: bytes,
        grant: dict[str, Any],
        *,
        version_headers: list[str] | None = None,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from app.services.exchange_receive import (  # type: ignore[import-not-found]
            ExchangeReceiveScope,
            lookup_exchange_receipt,
        )

        scope = ExchangeReceiveScope(
            dataset_id=str(grant["dataset_id"]),
            authorized_devices=frozenset({str(grant["source_device_id"])}),
            authorized_targets=frozenset({(str(grant["travel_id"]), str(grant["branch_id"]))}),
            can_write=bool(grant["can_write"]),
            can_lookup_receipt=bool(grant["can_lookup_receipt"]),
        )

        async def _op() -> dict[str, Any]:
            if self.before_commit_hook is not None:
                await self._invoke_before_commit_hook("receipt_lookup")
            return await lookup_exchange_receipt(
                self._store,
                raw_bytes,
                scope=scope,
                version_headers=version_headers,
                allow_v020_candidate=self.enable_expense_create_v020,
            )

        return self._run_with_lease(_op, kind="receipt_lookup", on_complete=on_complete)

    def read_expense_snapshot(
        self,
        grant: dict[str, Any],
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Read a consistent point-in-time read-only expense snapshot for this grant's branch."""
        from app.services.exchange_snapshot import (  # type: ignore[import-not-found]
            read_authorized_expense_snapshot,
        )

        async def _op() -> dict[str, Any]:
            if self.before_commit_hook is not None:
                await self._invoke_before_commit_hook("expense_snapshot")
            return await read_authorized_expense_snapshot(
                self._store,
                dataset_id=str(grant["dataset_id"]),
                travel_id=str(grant["travel_id"]),
                branch_id=str(grant["branch_id"]),
                requesting_source_device_id=str(grant["source_device_id"]),
            )

        return self._run_with_lease(_op, kind="expense_snapshot", on_complete=on_complete)

    def read_itinerary_snapshot(
        self,
        grant: dict[str, Any],
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Read a consistent point-in-time day-by-day read-only itinerary snapshot."""
        from app.services.itinerary_snapshot import (  # type: ignore[import-not-found]
            read_authorized_itinerary_snapshot,
        )

        async def _op() -> dict[str, Any]:
            if self.before_commit_hook is not None:
                await self._invoke_before_commit_hook("itinerary_snapshot")
            return await read_authorized_itinerary_snapshot(
                self._store,
                dataset_id=str(grant["dataset_id"]),
                travel_id=str(grant["travel_id"]),
                branch_id=str(grant["branch_id"]),
            )

        return self._run_with_lease(_op, kind="itinerary_snapshot", on_complete=on_complete)

    def read_exchange_scope(
        self,
        grant: dict[str, Any],
        *,
        contract_version: str = SCOPE_VERSION_V1,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Read the authoritative read-only authorization scope bound to this device's grant."""
        from app.services.exchange_scope import (  # type: ignore[import-not-found]
            read_authorized_exchange_scope,
        )

        async def _op() -> dict[str, Any]:
            return await read_authorized_exchange_scope(
                self.trip_db,
                paired_device_id=str(grant["paired_device_id"]),
                source_device_id=str(grant["source_device_id"]),
                dataset_id=str(grant["dataset_id"]),
                travel_id=str(grant["travel_id"]),
                branch_id=str(grant["branch_id"]),
                can_write=bool(grant.get("can_write")),
                can_lookup_receipt=bool(grant.get("can_lookup_receipt")),
                can_read_expense_snapshot=bool(grant.get("can_read_expense_snapshot")),
                can_read_itinerary_snapshot=bool(grant.get("can_read_itinerary_snapshot")),
                contract_version=contract_version,
                grant_version=str(grant.get("grant_version") or ""),
                enable_expense_create_v020=self.enable_expense_create_v020,
            )

        return self._run_with_lease(_op, kind="exchange_scope", on_complete=on_complete)

    def pull_outbound_patches(
        self,
        grant: dict[str, Any],
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Prepare & return pending expense.patch raw commands owned by this grant's device."""
        fault = self._consume_fault()
        tx_tracker: dict[str, Any] = {
            "tx_status": "none",
            "version_id": None,
            "checkpoint_updated": False,
        }

        def _mark_pull_committed() -> None:
            tx_tracker["tx_status"] = "committed"

        def _mark_pull_rolled_back() -> None:
            if tx_tracker["tx_status"] != "committed":
                tx_tracker["tx_status"] = "rolled_back"

        async def _pull() -> dict[str, Any]:
            from app.services.exchange_outbox import (  # type: ignore[import-not-found]
                _OUTBOUND_SELECT,
                outbound_patch_matches_grant,
                prepare_outbound_delivery,
            )

            cur = await self._store._conn.execute(
                _OUTBOUND_SELECT + " WHERE kind = 'expense.patch' "
                "  AND delivery_state != 'confirmed' "
                "  AND dataset_id = ? "
                "  AND session_id = ? "
                "  AND branch_id = ? "
                "ORDER BY created_at ASC, operation_id ASC",
                (
                    str(grant["dataset_id"]),
                    str(grant["travel_id"]),
                    str(grant["branch_id"]),
                ),
            )
            rows = await cur.fetchall()
            if self.before_commit_hook is not None:
                await self._invoke_before_commit_hook("patch_pull")
            items: list[dict[str, Any]] = []
            for row in rows:
                if not await outbound_patch_matches_grant(self._store._conn, row, grant):
                    continue
                prep = await prepare_outbound_delivery(
                    self._store,
                    dataset_id=str(row["dataset_id"]),
                    source_device_id=str(row["source_device_id"]),
                    operation_id=str(row["operation_id"]),
                    on_tx_committed=_mark_pull_committed,
                    on_tx_rolled_back=_mark_pull_rolled_back,
                )
                if prep.get("ok") and not prep.get("already_confirmed"):
                    rec = prep["record"]
                    raw_b: bytes = prep["raw_bytes"]
                    items.append(
                        {
                            "operation_id": rec["operation_id"],
                            "dataset_id": rec["dataset_id"],
                            "source_device_id": rec["source_device_id"],
                            "expected_revision_id": rec["expected_revision_id"],
                            "source_revision_id": rec["source_revision_id"],
                            "entity_id": rec["entity_id"],
                            "intent_sha256": rec["intent_sha256"],
                            "delivery_state": rec["delivery_state"],
                            "raw_command_json": raw_b.decode("utf-8"),
                        }
                    )
            if fault == "after_pull_prepare_before_reply" and items:
                raise _DropReplyAfterCommit("simulated HTTPS reply loss after pull prepare")
            return {"ok": True, "items": items}

        return self._run_with_lease(
            _pull, kind="patch_pull", tx_tracker=tx_tracker, on_complete=on_complete
        )

    def confirm_outbound_patch(
        self,
        raw_response: dict[str, Any],
        grant: dict[str, Any],
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Verify grant ownership, then confirm outbound patch via consume_outbound_receipt."""
        receipt = raw_response.get("receipt") if isinstance(raw_response, dict) else None
        op = receipt.get("operation") if isinstance(receipt, dict) else None
        if not isinstance(op, dict):
            if on_complete is not None:
                on_complete()
            return {"ok": False, "error": "invalid_response", "confirmed": False}
        dataset_id = op.get("dataset_id")
        source_device_id = op.get("source_device_id")
        operation_id = op.get("operation_id")
        if not all(
            isinstance(v, str) and 1 <= len(v) <= 256
            for v in (dataset_id, source_device_id, operation_id)
        ):
            if on_complete is not None:
                on_complete()
            return {"ok": False, "error": "invalid_response", "confirmed": False}
        assert isinstance(dataset_id, str) and isinstance(source_device_id, str)
        assert isinstance(operation_id, str)
        tx_tracker: dict[str, Any] = {
            "tx_status": "none",
            "version_id": None,
            "checkpoint_updated": False,
        }

        def _mark_confirm_committed() -> None:
            tx_tracker["tx_status"] = "committed"

        def _mark_confirm_rolled_back() -> None:
            tx_tracker["tx_status"] = "rolled_back"

        async def _confirm() -> dict[str, Any]:
            from app.services.exchange_outbox import (  # type: ignore[import-not-found]
                _OUTBOUND_SELECT,
                consume_outbound_receipt,
                outbound_patch_matches_grant,
            )

            # Use the exact same ownership check as pull before consuming the receipt.
            cur = await self._store._conn.execute(
                _OUTBOUND_SELECT + " WHERE kind = 'expense.patch' "
                "  AND dataset_id = ? "
                "  AND source_device_id = ? "
                "  AND operation_id = ?",
                (dataset_id, source_device_id, operation_id),
            )
            row = await cur.fetchone()
            if row is None or not await outbound_patch_matches_grant(self._store._conn, row, grant):
                return {"ok": False, "error": "unauthorized", "confirmed": False}
            if self.before_commit_hook is not None:
                await self._invoke_before_commit_hook("patch_confirm")
            return await consume_outbound_receipt(
                self._store,
                dataset_id=dataset_id,
                source_device_id=source_device_id,
                operation_id=operation_id,
                raw_response=raw_response,
                on_tx_committed=_mark_confirm_committed,
                on_tx_rolled_back=_mark_confirm_rolled_back,
            )

        return self._run_with_lease(
            _confirm, kind="patch_confirm", tx_tracker=tx_tracker, on_complete=on_complete
        )


class PairingCoordinator:
    """In-memory state machine for time-limited pairing sessions + persistent SQLite store."""

    def __init__(
        self,
        store: PairingStore,
        cert_sha256: str,
        *,
        request_lock_timeout: float = 30.0,
        control_lock_timeout: float = 30.0,
        mutation_hook: Callable[[str, str], None] | None = None,
    ) -> None:
        self.store = store
        self.cert_sha256 = cert_sha256
        self.fictional_trip = _load_fictional_trip()
        self.request_lock_timeout = float(request_lock_timeout)
        self.control_lock_timeout = float(control_lock_timeout)
        self.mutation_hook = mutation_hook
        self._lock = threading.Lock()
        self._device_gate = _DeviceExchangeGate()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._requests: dict[str, dict[str, Any]] = {}
        self._observed_source_devices: dict[str, dict[str, Any]] = {}

    def acquire_device_gate(self, device_id: str, *, timeout: float | None = None) -> bool:
        """Acquire exclusive per-device gate serializing business tx with grant mutations."""
        return self._device_gate.acquire(device_id, timeout=timeout)

    def release_device_gate(self, device_id: str) -> None:
        """Release exclusive per-device gate (callable from any thread / event loop)."""
        self._device_gate.release(device_id)

    def active_exchange_devices(self) -> list[str]:
        """Return device IDs currently holding the per-device exclusive gate."""
        return self._device_gate.active_devices()

    def wait_exchange_idle(self, *, timeout: float | None = None) -> bool:
        """Wait until no device holds the per-device exclusive gate."""
        return self._device_gate.wait_all_idle(timeout=timeout)

    def bind_exchange_grant(
        self,
        *,
        paired_device_id: str,
        dataset_id: str,
        source_device_id: str,
        travel_id: str,
        branch_id: str,
        can_write: bool = True,
        can_lookup_receipt: bool = True,
        can_read_expense_snapshot: bool = False,
        can_read_itinerary_snapshot: bool = False,
        trip_db: Path | None = None,
    ) -> dict[str, Any] | None:
        """Atomically rebind a device grant serialized against in-flight exchange tx."""
        if not self._device_gate.acquire(paired_device_id, timeout=self.control_lock_timeout):
            raise DeviceExchangeBusy("device has an in-flight exchange transaction")
        try:
            result = self.store.bind_exchange_grant(
                paired_device_id=paired_device_id,
                dataset_id=dataset_id,
                source_device_id=source_device_id,
                travel_id=travel_id,
                branch_id=branch_id,
                can_write=can_write,
                can_lookup_receipt=can_lookup_receipt,
                can_read_expense_snapshot=can_read_expense_snapshot,
                can_read_itinerary_snapshot=can_read_itinerary_snapshot,
                trip_db=trip_db,
            )
            if self.mutation_hook is not None:
                self.mutation_hook("bind_exchange", paired_device_id)
            return result
        finally:
            self._device_gate.release(paired_device_id)

    def set_snapshot_read_permission(
        self, paired_device_id: str, *, allow: bool
    ) -> dict[str, Any] | None:
        if not self._device_gate.acquire(paired_device_id, timeout=self.control_lock_timeout):
            raise DeviceExchangeBusy("device has an in-flight exchange transaction")
        try:
            result = self.store.set_snapshot_read_permission(paired_device_id, allow=allow)
            if self.mutation_hook is not None:
                self.mutation_hook("snapshot_permission", paired_device_id)
            return result
        finally:
            self._device_gate.release(paired_device_id)

    def set_itinerary_snapshot_permission(
        self, paired_device_id: str, *, allow: bool
    ) -> dict[str, Any] | None:
        if not self._device_gate.acquire(paired_device_id, timeout=self.control_lock_timeout):
            raise DeviceExchangeBusy("device has an in-flight exchange transaction")
        try:
            result = self.store.set_itinerary_snapshot_permission(paired_device_id, allow=allow)
            if self.mutation_hook is not None:
                self.mutation_hook("itinerary_snapshot_permission", paired_device_id)
            return result
        finally:
            self._device_gate.release(paired_device_id)

    def open_pairing_session(
        self, ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS
    ) -> dict[str, Any]:
        session_id = secrets.token_hex(16)
        pairing_code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        with self._lock:
            self._sessions[session_id] = {
                "pairing_session_id": session_id,
                "pairing_code": pairing_code,
                "expires_at": expires_at,
                "consumed": False,
            }
        return {
            "pairing_session_id": session_id,
            "pairing_code": pairing_code,
            "cert_sha256": self.cert_sha256,
            "expires_at": expires_at.isoformat(),
        }

    def handle_pair_request(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        sid = body.get("pairing_session_id")
        code = body.get("pairing_code")
        device_id = body.get("device_id")
        device_name = body.get("device_name")
        client_nonce = body.get("client_nonce")
        if not all(
            isinstance(x, str) and 1 <= len(x) <= 128
            for x in (sid, code, device_id, device_name, client_nonce)
        ):
            return 400, {"ok": False, "error": "invalid_request"}
        assert isinstance(sid, str) and isinstance(code, str)
        assert isinstance(device_id, str) and isinstance(device_name, str)
        assert isinstance(client_nonce, str)

        with self._lock:
            sess = self._sessions.get(sid)
            if sess is None or sess["consumed"]:
                return 403, {"ok": False, "error": "invalid_pairing_session"}
            if datetime.now(UTC) > sess["expires_at"]:
                return 403, {"ok": False, "error": "pairing_session_expired"}
            if not hmac.compare_digest(code, sess["pairing_code"]):
                return 403, {"ok": False, "error": "invalid_pairing_code"}

            server_nonce = secrets.token_hex(16)
            sas_code = compute_sas_code(
                pairing_code=sess["pairing_code"],
                cert_sha256=self.cert_sha256,
                pairing_session_id=sid,
                device_id=device_id,
                client_nonce=client_nonce,
                server_nonce=server_nonce,
            )
            request_id = secrets.token_hex(12)
            self._requests[request_id] = {
                "request_id": request_id,
                "pairing_session_id": sid,
                "device_id": device_id,
                "device_name": device_name,
                "client_nonce": client_nonce,
                "server_nonce": server_nonce,
                "sas_code": sas_code,
                "expires_at": sess["expires_at"],
                "status": "awaiting_desktop_confirm",
                "token_delivered": False,
            }
        return 200, {
            "ok": True,
            "request_id": request_id,
            "server_nonce": server_nonce,
            "sas_code": sas_code,
            "status": "awaiting_desktop_confirm",
        }

    def approve_request(self, request_id: str, sas_code: str) -> tuple[int, dict[str, Any]]:
        """Approve pairing into approved_pending_claim; do NOT overwrite active credentials yet."""
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return 404, {"ok": False, "error": "request_not_found"}
            if req["status"] != "awaiting_desktop_confirm":
                return 409, {"ok": False, "error": f"invalid_state:{req['status']}"}
            if not hmac.compare_digest(sas_code, req["sas_code"]):
                return 403, {"ok": False, "error": "sas_mismatch"}
            sess = self._sessions.get(req["pairing_session_id"])
            if sess is None or sess["consumed"] or datetime.now(UTC) > sess["expires_at"]:
                req["status"] = "expired"
                return 409, {"ok": False, "error": "pairing_session_unavailable"}

            sess["consumed"] = True
            req["status"] = "approved_pending_claim"
            return 200, {
                "ok": True,
                "request_id": request_id,
                "device_id": req["device_id"],
                "status": "approved_pending_claim",
            }

    def reject_request(self, request_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return 404, {"ok": False, "error": "request_not_found"}
            req["status"] = "rejected"
            return 200, {"ok": True, "request_id": request_id, "status": "rejected"}

    def revoke_device(self, device_id: str) -> bool:
        """Revoke active paired credential AND invalidate any in-flight requests for device_id."""
        if not self._device_gate.acquire(device_id, timeout=self.control_lock_timeout):
            raise DeviceExchangeBusy("device has an in-flight exchange transaction")
        try:
            invalidated_pending = False
            with self._lock:
                # Serialize persistent revocation and pending-request invalidation with claim
                # and any in-flight /exchange/* operations for this device.
                revoked_active = self.store.revoke_device(device_id)
                self._observed_source_devices.pop(device_id, None)
                for req in self._requests.values():
                    if req["device_id"] == device_id and req["status"] in (
                        "awaiting_desktop_confirm",
                        "approved_pending_claim",
                    ):
                        req["status"] = "revoked"
                        invalidated_pending = True
            if self.mutation_hook is not None:
                self.mutation_hook("revoke", device_id)
            return revoked_active or invalidated_pending
        finally:
            self._device_gate.release(device_id)

    def handle_pair_complete(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        request_id = body.get("request_id")
        device_id = body.get("device_id")
        client_nonce = body.get("client_nonce")
        sas_code = body.get("sas_code")
        if not all(
            isinstance(x, str) and 1 <= len(x) <= 128
            for x in (request_id, device_id, client_nonce, sas_code)
        ):
            return 400, {"ok": False, "error": "invalid_request"}
        assert isinstance(request_id, str) and isinstance(device_id, str)
        assert isinstance(client_nonce, str) and isinstance(sas_code, str)

        if not self._device_gate.acquire(device_id, timeout=self.control_lock_timeout):
            return 503, {"ok": False, "error": "device_exchange_busy"}
        try:
            with self._lock:
                req = self._requests.get(request_id)
                if req is None:
                    return 404, {"ok": False, "error": "request_not_found"}
                if (
                    req["device_id"] != device_id
                    or not hmac.compare_digest(req["client_nonce"], client_nonce)
                    or not hmac.compare_digest(req["sas_code"], sas_code)
                ):
                    return 403, {"ok": False, "error": "pairing_proof_mismatch"}
                if req["status"] == "awaiting_desktop_confirm":
                    if datetime.now(UTC) > req["expires_at"]:
                        req["status"] = "expired"
                        return 403, {"ok": False, "error": "pairing_request_expired"}
                    return 409, {"ok": False, "error": "awaiting_desktop_confirm"}
                if req["status"] == "rejected":
                    return 403, {"ok": False, "error": "pairing_rejected"}
                if req["status"] == "revoked":
                    return 403, {"ok": False, "error": "pairing_revoked"}
                if req["status"] == "expired" or datetime.now(UTC) > req["expires_at"]:
                    req["status"] = "expired"
                    return 403, {"ok": False, "error": "pairing_request_expired"}
                if req["token_delivered"] or req["status"] == "completed":
                    return 409, {"ok": False, "error": "token_already_delivered"}
                if req["status"] != "approved_pending_claim":
                    return 409, {"ok": False, "error": f"invalid_state:{req['status']}"}

                # Activate new credential atomically ONLY when mobile claims within TTL.
                raw_token = secrets.token_urlsafe(32)
                token_sha256 = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
                self.store.save_paired_device(req["device_id"], req["device_name"], token_sha256)
                req["status"] = "completed"
                req["token_delivered"] = True
                return 200, {
                    "ok": True,
                    "status": "paired",
                    "device_id": device_id,
                    "device_token": raw_token,
                    "cert_sha256": self.cert_sha256,
                }
        finally:
            self._device_gate.release(device_id)

    def list_pending_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "request_id": r["request_id"],
                    "device_id": r["device_id"],
                    "device_name": r["device_name"],
                    "sas_code": r["sas_code"],
                    "status": r["status"],
                }
                for r in self._requests.values()
            ]

    def record_observed_source_device(
        self, paired_device_id: str, raw_bytes: bytes, route: str
    ) -> None:
        """Record an in-memory verifiable source_device_id hint from an authenticated request."""
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(parsed, dict):
            return
        op = parsed.get("operation")
        if not isinstance(op, dict):
            return
        src = op.get("source_device_id")
        if not isinstance(src, str) or not 1 <= len(src.strip()) <= 256:
            return
        with self._lock:
            self._observed_source_devices[paired_device_id] = {
                "paired_device_id": paired_device_id,
                "source_device_id": src.strip(),
                "route": route,
                "observed_at": datetime.now(UTC).isoformat(),
            }

    def list_observed_source_devices(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._observed_source_devices.items()}


def _read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any] | None:
    length_hdr = handler.headers.get("Content-Length")
    if not length_hdr:
        return {}
    try:
        length = int(length_hdr)
    except ValueError:
        return None
    if length < 0 or length > 65536:
        return None
    raw = handler.rfile.read(length) if length > 0 else b"{}"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: dict[str, Any],
    *,
    close_connection: bool = False,
) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    if close_connection:
        handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(data)


def _send_early_reject_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: dict[str, Any],
    *,
    max_drain_bytes: int = OVERSIZE_REJECT_MAX_DRAIN_BYTES,
    max_wait_seconds: float = OVERSIZE_REJECT_MAX_WAIT_SECONDS,
) -> int:
    """Send an early JSON rejection with bounded RFC 7230 §6.6 drain/linger.

    Flushing the response before draining allows clients that read early to receive the JSON
    immediately; draining up to ``max_drain_bytes`` within ``max_wait_seconds`` allows blocking
    clients (notably Windows Winsock + TLS) to finish writing moderate oversize bodies and read
    the complete rejection JSON without TCP RST, while keeping reads and wait time strictly
    bounded.
    """
    handler.close_connection = True
    _send_json(handler, status, payload, close_connection=True)
    with suppress(OSError, ValueError):
        handler.wfile.flush()

    length_hdr = handler.headers.get("Content-Length")
    declared_body_bytes = 0
    if length_hdr:
        try:
            declared_body_bytes = max(0, int(length_hdr))
        except ValueError:
            declared_body_bytes = 0

    conn = getattr(handler, "connection", None)
    if conn is None or declared_body_bytes <= 0:
        return 0
    try:
        prev_timeout = conn.gettimeout()
    except OSError:
        return 0

    deadline = time.monotonic() + max(0.0, max_wait_seconds)
    drain_cap = max(0, max_drain_bytes)
    drain_target = min(declared_body_bytes, drain_cap)
    drained = 0
    eof = False
    try:
        while drained < drain_target:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                break
            conn.settimeout(max(0.005, min(0.05, remaining_time)))
            to_read = min(OVERSIZE_REJECT_CHUNK_BYTES, drain_target - drained)
            try:
                chunk = handler.rfile.read1(to_read)
            except TimeoutError:
                continue
            except (OSError, ssl.SSLError, ValueError):
                eof = True
                break
            if not chunk:
                eof = True
                break
            drained += len(chunk)

        with suppress(OSError):
            conn.shutdown(socket.SHUT_WR)

        truncated = declared_body_bytes > drain_cap
        while not eof and not truncated:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                break
            conn.settimeout(max(0.005, min(0.05, remaining_time)))
            try:
                chunk = handler.rfile.read1(1)
            except TimeoutError:
                continue
            except (OSError, ssl.SSLError, ValueError):
                break
            if not chunk:
                break
            # Unexpected trailing data after Connection: close; stop immediately.
            break
    finally:
        with suppress(OSError):
            conn.settimeout(prev_timeout)
    return drained


def _read_raw_body(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int = LEGACY_MAX_RAW_BODY_BYTES,
    oversize_as_413: bool = False,
) -> tuple[bytes | None, tuple[int, dict[str, Any]] | None]:
    length_hdr = handler.headers.get("Content-Length")
    if not length_hdr:
        return b"", None
    try:
        length = int(length_hdr)
    except ValueError:
        return None, (400, {"ok": False, "error": "invalid_body"})
    if length < 0:
        return None, (400, {"ok": False, "error": "invalid_body"})
    if length > max_bytes:
        if oversize_as_413:
            return None, (
                413,
                {
                    "ok": False,
                    "error": "payload_too_large",
                    "max_raw_body_bytes": max_bytes,
                },
            )
        return None, (400, {"ok": False, "error": "invalid_body"})
    return (handler.rfile.read(length) if length > 0 else b""), None


def _exchange_http_status(result: dict[str, Any], *, is_v020_candidate: bool = False) -> int:
    if result.get("ok") is True:
        return 200
    err = str(result.get("error", ""))
    if err == "unauthorized":
        return 403
    if err == "target_not_found":
        return 404
    if is_v020_candidate:
        if err == "payload_too_large":
            return 413
        if err == "unsupported_capability":
            return 422
        if err == "storage_busy":
            return 503
        if err in (
            "unprovable_ancestor",
            "entity_history_conflict",
            "expense_limit_exceeded",
            "outbound_patch_order_conflict",
        ):
            return 409
    if err in (
        "intent_conflict",
        "baseline_conflict",
        "entity_exists",
        "invalid_target_state",
        "target_unavailable",
        "grant_version_mismatch",
    ):
        return 409
    return 400


def _make_lan_handler(
    coordinator: PairingCoordinator,
    exchange_bridge: _TripExchangeBridge | None = None,
) -> type[BaseHTTPRequestHandler]:
    class LanHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _authenticate_paired_device(self) -> tuple[str, str] | None:
            auth = self.headers.get("Authorization", "")
            device_id = self.headers.get("X-Device-Id", "")
            if not auth.startswith("Bearer ") or not device_id:
                _send_json(self, 401, {"ok": False, "error": "unauthorized"})
                return None
            token = auth[len("Bearer ") :]
            verdict = coordinator.store.verify_bearer(device_id, token)
            if verdict == "revoked":
                _send_json(self, 403, {"ok": False, "error": "device_revoked"})
                return None
            if verdict != "active":
                _send_json(self, 401, {"ok": False, "error": "unauthorized"})
                return None
            return device_id, token

        def _parse_scope_version(self) -> tuple[str | None, str | None]:
            values = self.headers.get_all("X-Exchange-Scope-Version")
            if not values:
                return SCOPE_VERSION_V1, None
            if len(values) != 1:
                return None, "unsupported_scope_version"
            raw = values[0]
            if raw not in SUPPORTED_SCOPE_VERSIONS:
                return None, "unsupported_scope_version"
            return raw, None

        def _parse_expected_grant_version(self) -> tuple[str | None, str | None]:
            values = self.headers.get_all("X-Exchange-Grant-Version")
            if not values:
                return None, None
            if len(values) != 1:
                return None, "invalid_grant_version"
            raw = values[0]
            if not isinstance(raw, str) or len(raw) > 64 or not GRANT_VERSION_RE.match(raw):
                return None, "invalid_grant_version"
            return raw, None

        def _authorize_exchange_locked(
            self,
            device_id: str,
            token: str,
            *,
            expected_grant_version: str | None = None,
        ) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
            verdict = coordinator.store.verify_bearer(device_id, token)
            if verdict == "revoked":
                return None, (403, {"ok": False, "error": "device_revoked"})
            if verdict != "active":
                return None, (401, {"ok": False, "error": "unauthorized"})
            grant = coordinator.store.get_exchange_grant(device_id, token)
            if grant is None:
                return None, (403, {"ok": False, "error": "exchange_not_authorized"})
            if exchange_bridge is not None and not _safe_str_equal(
                str(grant.get("dataset_id") or ""), exchange_bridge.dataset_id
            ):
                return None, (403, {"ok": False, "error": "exchange_not_authorized"})
            if expected_grant_version is not None:
                actual_gv = str(grant.get("grant_version") or "")
                if not actual_gv or not _safe_str_equal(actual_gv, expected_grant_version):
                    return None, (409, {"ok": False, "error": "grant_version_mismatch"})
            return grant, None

        def do_GET(self) -> None:
            if self.path == "/health":
                _send_json(
                    self,
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "protocol": PROTOCOL_VERSION,
                        "cert_sha256": coordinator.cert_sha256,
                        "exchange_enabled": exchange_bridge is not None,
                    },
                )
                return
            if self.path == "/trip/fictional":
                if self._authenticate_paired_device() is None:
                    return
                _send_json(self, 200, {"ok": True, "trip": coordinator.fictional_trip})
                return
            if self.path == "/exchange/scope":
                auth_info = self._authenticate_paired_device()
                if auth_info is None:
                    return
                device_id, token = auth_info
                if exchange_bridge is None:
                    _send_json(self, 503, {"ok": False, "error": "exchange_not_enabled"})
                    return
                scope_version, scope_err = self._parse_scope_version()
                if scope_err is not None or scope_version is None:
                    _send_json(self, 400, {"ok": False, "error": "unsupported_scope_version"})
                    return
                if not coordinator.acquire_device_gate(
                    device_id, timeout=coordinator.request_lock_timeout
                ):
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                lease_handed_off = False
                try:
                    grant, err_resp = self._authorize_exchange_locked(device_id, token)
                    if err_resp is not None or grant is None:
                        assert err_resp is not None
                        _send_json(self, err_resp[0], err_resp[1])
                        return
                    lease_handed_off = True
                    result = exchange_bridge.read_exchange_scope(
                        grant,
                        contract_version=scope_version,
                        on_complete=lambda: coordinator.release_device_gate(device_id),
                    )
                except ExchangeOperationTimeout:
                    _send_json(self, 504, {"ok": False, "error": "exchange_timeout"})
                    return
                except (ExchangeOperationCancelled, ExchangeBridgeClosing):
                    _send_json(self, 503, {"ok": False, "error": "server_stopping"})
                    return
                finally:
                    if not lease_handed_off:
                        coordinator.release_device_gate(device_id)
                _send_json(self, _exchange_http_status(result), result)
                return
            if self.path == "/exchange/expense-snapshot":
                auth_info = self._authenticate_paired_device()
                if auth_info is None:
                    return
                device_id, token = auth_info
                if exchange_bridge is None:
                    _send_json(self, 503, {"ok": False, "error": "exchange_not_enabled"})
                    return
                expected_gv, gv_err = self._parse_expected_grant_version()
                if gv_err is not None:
                    _send_json(self, 400, {"ok": False, "error": gv_err})
                    return
                if not coordinator.acquire_device_gate(
                    device_id, timeout=coordinator.request_lock_timeout
                ):
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                lease_handed_off = False
                try:
                    grant, err_resp = self._authorize_exchange_locked(
                        device_id, token, expected_grant_version=expected_gv
                    )
                    if err_resp is not None or grant is None:
                        assert err_resp is not None
                        _send_json(self, err_resp[0], err_resp[1])
                        return
                    if not bool(grant.get("can_read_expense_snapshot")):
                        _send_json(self, 403, {"ok": False, "error": "unauthorized"})
                        return
                    lease_handed_off = True
                    result = exchange_bridge.read_expense_snapshot(
                        grant,
                        on_complete=lambda: coordinator.release_device_gate(device_id),
                    )
                except ExchangeOperationTimeout:
                    _send_json(self, 504, {"ok": False, "error": "exchange_timeout"})
                    return
                except (ExchangeOperationCancelled, ExchangeBridgeClosing):
                    _send_json(self, 503, {"ok": False, "error": "server_stopping"})
                    return
                finally:
                    if not lease_handed_off:
                        coordinator.release_device_gate(device_id)
                _send_json(self, _exchange_http_status(result), result)
                return
            if self.path == "/exchange/itinerary-snapshot":
                auth_info = self._authenticate_paired_device()
                if auth_info is None:
                    return
                device_id, token = auth_info
                if exchange_bridge is None:
                    _send_json(self, 503, {"ok": False, "error": "exchange_not_enabled"})
                    return
                expected_gv, gv_err = self._parse_expected_grant_version()
                if gv_err is not None:
                    _send_json(self, 400, {"ok": False, "error": gv_err})
                    return
                if not coordinator.acquire_device_gate(
                    device_id, timeout=coordinator.request_lock_timeout
                ):
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                lease_handed_off = False
                try:
                    grant, err_resp = self._authorize_exchange_locked(
                        device_id, token, expected_grant_version=expected_gv
                    )
                    if err_resp is not None or grant is None:
                        assert err_resp is not None
                        _send_json(self, err_resp[0], err_resp[1])
                        return
                    if not bool(grant.get("can_read_itinerary_snapshot")):
                        _send_json(self, 403, {"ok": False, "error": "unauthorized"})
                        return
                    lease_handed_off = True
                    result = exchange_bridge.read_itinerary_snapshot(
                        grant,
                        on_complete=lambda: coordinator.release_device_gate(device_id),
                    )
                except ExchangeOperationTimeout:
                    _send_json(self, 504, {"ok": False, "error": "exchange_timeout"})
                    return
                except (ExchangeOperationCancelled, ExchangeBridgeClosing):
                    _send_json(self, 503, {"ok": False, "error": "server_stopping"})
                    return
                finally:
                    if not lease_handed_off:
                        coordinator.release_device_gate(device_id)
                _send_json(self, _exchange_http_status(result), result)
                return
            _send_json(self, 404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if self.path in (
                "/exchange/expense-create",
                "/exchange/receipt-lookup",
                "/exchange/expense-patch/pull",
                "/exchange/expense-patch/confirm",
            ):
                auth_info = self._authenticate_paired_device()
                if auth_info is None:
                    return
                device_id, token = auth_info
                if exchange_bridge is None:
                    _send_json(self, 503, {"ok": False, "error": "exchange_not_enabled"})
                    return
                expected_gv, gv_err = self._parse_expected_grant_version()
                if gv_err is not None:
                    _send_json(self, 400, {"ok": False, "error": gv_err})
                    return
                create_version_headers = self.headers.get_all("X-Exchange-Expense-Create-Version")
                is_v020_candidate_path = (
                    self.path in ("/exchange/expense-create", "/exchange/receipt-lookup")
                    and exchange_bridge.enable_expense_create_v020
                    and bool(create_version_headers)
                    and len(create_version_headers) == 1
                    and create_version_headers[0].strip() == EXPENSE_CREATE_VERSION_V020
                )
                raw_bytes, raw_err = _read_raw_body(
                    self,
                    max_bytes=(
                        EXCHANGE_MAX_RAW_BODY_BYTES
                        if is_v020_candidate_path
                        else LEGACY_MAX_RAW_BODY_BYTES
                    ),
                    oversize_as_413=is_v020_candidate_path,
                )
                if raw_err is not None or raw_bytes is None:
                    assert raw_err is not None
                    _send_early_reject_json(self, raw_err[0], raw_err[1])
                    return
                parsed_confirm: dict[str, Any] | None = None
                if self.path == "/exchange/expense-patch/confirm":
                    try:
                        parsed = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        _send_json(self, 400, {"ok": False, "error": "invalid_json"})
                        return
                    if not isinstance(parsed, dict):
                        _send_json(self, 400, {"ok": False, "error": "invalid_json"})
                        return
                    parsed_confirm = parsed
                if not coordinator.acquire_device_gate(
                    device_id, timeout=coordinator.request_lock_timeout
                ):
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                lease_handed_off = False
                try:
                    grant, err_resp = self._authorize_exchange_locked(
                        device_id, token, expected_grant_version=expected_gv
                    )
                    if err_resp is not None or grant is None:
                        assert err_resp is not None
                        if err_resp[1].get("error") == "exchange_not_authorized" and self.path in (
                            "/exchange/expense-create",
                            "/exchange/receipt-lookup",
                        ):
                            coordinator.record_observed_source_device(
                                device_id, raw_bytes, self.path
                            )
                        _send_json(self, err_resp[0], err_resp[1])
                        return
                    release_cb = lambda: coordinator.release_device_gate(device_id)  # noqa: E731
                    if self.path == "/exchange/expense-create":
                        lease_handed_off = True
                        result = exchange_bridge.receive_expense_create(
                            raw_bytes,
                            grant,
                            version_headers=create_version_headers,
                            on_complete=release_cb,
                        )
                        if not result.get("ok") and result.get("error") == "unauthorized":
                            coordinator.record_observed_source_device(
                                device_id, raw_bytes, self.path
                            )
                    elif self.path == "/exchange/receipt-lookup":
                        lease_handed_off = True
                        result = exchange_bridge.lookup_receipt(
                            raw_bytes,
                            grant,
                            version_headers=create_version_headers,
                            on_complete=release_cb,
                        )
                        if not result.get("ok") and result.get("error") == "unauthorized":
                            coordinator.record_observed_source_device(
                                device_id, raw_bytes, self.path
                            )
                    elif self.path == "/exchange/expense-patch/pull":
                        if not bool(grant["can_write"]):
                            _send_json(self, 403, {"ok": False, "error": "unauthorized"})
                            return
                        lease_handed_off = True
                        result = exchange_bridge.pull_outbound_patches(
                            grant, on_complete=release_cb
                        )
                    else:
                        if not bool(grant["can_write"]):
                            _send_json(self, 403, {"ok": False, "error": "unauthorized"})
                            return
                        assert parsed_confirm is not None
                        lease_handed_off = True
                        result = exchange_bridge.confirm_outbound_patch(
                            parsed_confirm, grant, on_complete=release_cb
                        )
                except _DropReplyAfterCommit:
                    self.close_connection = True
                    return
                except ExchangeOperationTimeout:
                    _send_json(self, 504, {"ok": False, "error": "exchange_timeout"})
                    return
                except (ExchangeOperationCancelled, ExchangeBridgeClosing):
                    _send_json(self, 503, {"ok": False, "error": "server_stopping"})
                    return
                finally:
                    if not lease_handed_off:
                        coordinator.release_device_gate(device_id)
                _send_json(
                    self,
                    _exchange_http_status(result, is_v020_candidate=is_v020_candidate_path),
                    result,
                )
                return

            body = _read_json_body(self)
            if body is None:
                _send_json(self, 400, {"ok": False, "error": "invalid_json"})
                return
            if self.path == "/pair/request":
                code, payload = coordinator.handle_pair_request(body)
                _send_json(self, code, payload)
                return
            if self.path == "/pair/complete":
                code, payload = coordinator.handle_pair_complete(body)
                _send_json(self, code, payload)
                return
            _send_json(self, 404, {"ok": False, "error": "not_found"})

    return LanHandler


def _make_control_handler(
    coordinator: PairingCoordinator,
    control_token: str,
    stop_event: threading.Event,
    exchange_bridge: _TripExchangeBridge | None = None,
    *,
    lan_host: str = "127.0.0.1",
    lan_port_getter: Any = None,
) -> type[BaseHTTPRequestHandler]:
    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_auth(self) -> bool:
            got = self.headers.get("X-Control-Token", "")
            if not _safe_str_equal(got, control_token):
                _send_json(self, 401, {"ok": False, "error": "unauthorized"})
                return False
            return True

        def _lan_endpoint(self) -> dict[str, Any]:
            port_val = int(lan_port_getter()) if callable(lan_port_getter) else 0
            return {"lan_host": lan_host, "lan_port": port_val}

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            parsed_url = urlsplit(self.path)
            route = parsed_url.path
            if route == "/control/health":
                # O(1) constant-size liveness response completely decoupled from history size.
                _send_json(
                    self,
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        **self._lan_endpoint(),
                        "cert_sha256": coordinator.cert_sha256,
                        "exchange_enabled": exchange_bridge is not None,
                        "dataset_id": (
                            exchange_bridge.dataset_id if exchange_bridge is not None else None
                        ),
                        "database_kind": (
                            exchange_bridge.database_kind if exchange_bridge is not None else None
                        ),
                        "expense_create_v020_enabled": bool(
                            exchange_bridge is not None
                            and exchange_bridge.enable_expense_create_v020
                        ),
                    },
                )
                return
            if route == "/control/status":
                devices = coordinator.store.list_devices()
                grants = coordinator.store.list_exchange_grants()
                grant_history = coordinator.store.list_exchange_grant_history()
                outbound_summary = (
                    classify_outbound_corrections(
                        exchange_bridge.trip_db,
                        devices=devices,
                        exchange_grants=grants,
                        grant_history=grant_history,
                        dataset_id=exchange_bridge.dataset_id,
                        include_items=False,
                    )["summary"]
                    if exchange_bridge is not None
                    else None
                )
                _send_json(
                    self,
                    200,
                    {
                        "ok": True,
                        **self._lan_endpoint(),
                        "cert_sha256": coordinator.cert_sha256,
                        "exchange_enabled": exchange_bridge is not None,
                        "dataset_id": (
                            exchange_bridge.dataset_id if exchange_bridge is not None else None
                        ),
                        "database_kind": (
                            exchange_bridge.database_kind if exchange_bridge is not None else None
                        ),
                        "expense_create_v020_enabled": bool(
                            exchange_bridge is not None
                            and exchange_bridge.enable_expense_create_v020
                        ),
                        "pending_requests": coordinator.list_pending_requests(),
                        "devices": devices,
                        "exchange_grants": grants,
                        "observed_source_devices": coordinator.list_observed_source_devices(),
                        "outbound_corrections_summary": outbound_summary,
                    },
                )
                return
            if route == "/control/outbound-corrections":
                qs = parse_qs(parsed_url.query, keep_blank_values=False)
                branch_filter = qs.get("branch_id", [None])[0]
                travel_filter = qs.get("travel_id", [None])[0]
                raw_limit = qs.get("limit", [None])[0]
                raw_offset = qs.get("offset", [None])[0]
                max_items = 40
                offset = 0
                if raw_limit is not None:
                    try:
                        max_items = int(raw_limit)
                        if not 0 <= max_items <= 100:
                            raise ValueError("invalid page size")
                    except ValueError:
                        _send_json(self, 400, {"ok": False, "error": "invalid_query"})
                        return
                if raw_offset is not None:
                    try:
                        offset = int(raw_offset)
                        if offset < 0:
                            raise ValueError("negative offset")
                    except ValueError:
                        _send_json(self, 400, {"ok": False, "error": "invalid_query"})
                        return
                devices = coordinator.store.list_devices()
                grants = coordinator.store.list_exchange_grants()
                grant_history = coordinator.store.list_exchange_grant_history()
                outbound_corrections = (
                    classify_outbound_corrections(
                        exchange_bridge.trip_db,
                        devices=devices,
                        exchange_grants=grants,
                        grant_history=grant_history,
                        branch_id=branch_filter,
                        travel_id=travel_filter,
                        dataset_id=exchange_bridge.dataset_id,
                        include_items=True,
                        max_items=max_items,
                        offset=offset,
                    )
                    if exchange_bridge is not None
                    else None
                )
                _send_json(
                    self,
                    200,
                    {
                        "ok": True,
                        "exchange_enabled": exchange_bridge is not None,
                        "dataset_id": (
                            exchange_bridge.dataset_id if exchange_bridge is not None else None
                        ),
                        "outbound_corrections": outbound_corrections,
                    },
                )
                return
            _send_json(self, 404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            body = _read_json_body(self)
            if body is None:
                _send_json(self, 400, {"ok": False, "error": "invalid_json"})
                return
            if self.path == "/control/pairing/open":
                ttl = int(body.get("ttl_seconds", DEFAULT_PAIRING_TTL_SECONDS))
                session = coordinator.open_pairing_session(ttl)
                _send_json(
                    self,
                    200,
                    {
                        "ok": True,
                        **self._lan_endpoint(),
                        **session,
                        "protocol": PROTOCOL_VERSION,
                        "pairing_session": session,
                    },
                )
                return
            if self.path == "/control/pairing/approve":
                code, payload = coordinator.approve_request(
                    str(body.get("request_id", "")), str(body.get("sas_code", ""))
                )
                _send_json(self, code, payload)
                return
            if self.path == "/control/pairing/reject":
                code, payload = coordinator.reject_request(str(body.get("request_id", "")))
                _send_json(self, code, payload)
                return
            if self.path == "/control/devices/revoke":
                device_id = str(body.get("device_id", ""))
                try:
                    revoked = coordinator.revoke_device(device_id)
                except DeviceExchangeBusy:
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                _send_json(
                    self,
                    200 if revoked else 404,
                    {"ok": revoked, "device_id": device_id, "revoked": revoked},
                )
                return
            if self.path == "/control/devices/bind-exchange":
                if exchange_bridge is None:
                    _send_json(self, 409, {"ok": False, "error": "exchange_not_enabled"})
                    return
                req_str_fields = (
                    "device_id",
                    "dataset_id",
                    "source_device_id",
                    "travel_id",
                    "branch_id",
                )
                if not all(
                    isinstance(body.get(k), str) and 1 <= len(body[k]) <= 256
                    for k in req_str_fields
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_grant"})
                    return
                can_write = body.get("can_write", True)
                can_lookup = body.get("can_lookup_receipt", True)
                can_read_snapshot = body.get("can_read_expense_snapshot", False)
                can_read_itinerary = body.get("can_read_itinerary_snapshot", False)
                if (
                    type(can_write) is not bool
                    or type(can_lookup) is not bool
                    or type(can_read_snapshot) is not bool
                    or type(can_read_itinerary) is not bool
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_grant"})
                    return
                if exchange_bridge is not None and not _safe_str_equal(
                    body["dataset_id"], exchange_bridge.dataset_id
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_grant"})
                    return
                try:
                    grant = coordinator.bind_exchange_grant(
                        paired_device_id=body["device_id"],
                        dataset_id=body["dataset_id"],
                        source_device_id=body["source_device_id"],
                        travel_id=body["travel_id"],
                        branch_id=body["branch_id"],
                        can_write=can_write,
                        can_lookup_receipt=can_lookup,
                        can_read_expense_snapshot=can_read_snapshot,
                        can_read_itinerary_snapshot=can_read_itinerary,
                        trip_db=exchange_bridge.trip_db,
                    )
                except DeviceExchangeBusy:
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                except SourceDeviceAlreadyBoundError:
                    _send_json(
                        self,
                        409,
                        {"ok": False, "error": "source_device_already_bound"},
                    )
                    return
                if grant is None:
                    _send_json(self, 404, {"ok": False, "error": "active_device_not_found"})
                    return
                _send_json(self, 200, {"ok": True, "grant": grant})
                return
            if self.path == "/control/devices/snapshot-permission":
                device_id = body.get("device_id")
                allow = body.get("can_read_expense_snapshot")
                if (
                    not isinstance(device_id, str)
                    or not (1 <= len(device_id) <= 256)
                    or type(allow) is not bool
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_grant"})
                    return
                try:
                    grant = coordinator.set_snapshot_read_permission(device_id, allow=allow)
                except DeviceExchangeBusy:
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                except SourceDeviceAlreadyBoundError:
                    _send_json(
                        self,
                        409,
                        {"ok": False, "error": "source_device_already_bound"},
                    )
                    return
                if grant is None:
                    _send_json(self, 404, {"ok": False, "error": "exchange_grant_not_found"})
                    return
                _send_json(self, 200, {"ok": True, "grant": grant})
                return
            if self.path == "/control/devices/itinerary-snapshot-permission":
                device_id = body.get("device_id")
                allow = body.get("can_read_itinerary_snapshot")
                if (
                    not isinstance(device_id, str)
                    or not (1 <= len(device_id) <= 256)
                    or type(allow) is not bool
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_grant"})
                    return
                try:
                    grant = coordinator.set_itinerary_snapshot_permission(device_id, allow=allow)
                except DeviceExchangeBusy:
                    _send_json(self, 503, {"ok": False, "error": "device_exchange_busy"})
                    return
                except SourceDeviceAlreadyBoundError:
                    _send_json(
                        self,
                        409,
                        {"ok": False, "error": "source_device_already_bound"},
                    )
                    return
                if grant is None:
                    _send_json(self, 404, {"ok": False, "error": "exchange_grant_not_found"})
                    return
                _send_json(self, 200, {"ok": True, "grant": grant})
                return
            if self.path == "/control/exchange/fault":
                if exchange_bridge is None:
                    _send_json(self, 503, {"ok": False, "error": "exchange_not_enabled"})
                    return
                fault = body.get("fault")
                if fault not in (
                    None,
                    "after_commit_before_reply",
                    "after_pull_prepare_before_reply",
                ):
                    _send_json(self, 400, {"ok": False, "error": "invalid_fault"})
                    return
                exchange_bridge.arm_fault_once(fault)
                _send_json(self, 200, {"ok": True, "fault": fault})
                return
            if self.path == "/control/stop":
                _send_json(self, 200, {"ok": True, "stopping": True})
                stop_event.set()
                return
            _send_json(self, 404, {"ok": False, "error": "not_found"})

    return ControlHandler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Suppress expected client-abort SSL/pipe tracebacks and track active handler threads."""

    # On Windows, SO_REUSEADDR allows silently sharing an actively listening TCP port;
    # disabling it guarantees port-in-use conflicts fail explicitly.
    allow_reuse_address = os.name != "nt"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._active_req_lock = threading.Lock()
        self._active_req_cond = threading.Condition(self._active_req_lock)
        self._active_req_threads: set[threading.Thread] = set()

    def process_request(self, request: Any, client_address: Any) -> None:
        t = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=self.daemon_threads,
        )
        with self._active_req_lock:
            self._active_req_threads.add(t)
        try:
            t.start()
        except BaseException:
            with self._active_req_lock:
                self._active_req_threads.discard(t)
                if not self._active_req_threads:
                    self._active_req_cond.notify_all()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        current = threading.current_thread()
        with self._active_req_lock:
            self._active_req_threads.add(current)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._active_req_lock:
                self._active_req_threads.discard(current)
                if not self._active_req_threads:
                    self._active_req_cond.notify_all()

    def active_request_count(self, *, exclude_current: bool = True) -> int:
        current = threading.current_thread()
        with self._active_req_lock:
            if exclude_current:
                return sum(1 for t in self._active_req_threads if t is not current)
            return len(self._active_req_threads)

    def wait_active_requests(
        self, *, timeout: float | None = None, exclude_current: bool = True
    ) -> bool:
        current = threading.current_thread()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, timeout))
        with self._active_req_lock:
            while True:
                remaining = [
                    t
                    for t in self._active_req_threads
                    if (t is not current if exclude_current else True)
                ]
                if not remaining:
                    return True
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return False
                    self._active_req_cond.wait(timeout=left)
                else:
                    self._active_req_cond.wait()

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(
            exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLError)
        ):
            return
        super().handle_error(request, client_address)


class ForegroundPairingServer:
    """Manage the foreground HTTPS LAN listener and loopback-only control listener."""

    def __init__(
        self,
        state_dir: Path,
        *,
        bind_host: str = "127.0.0.1",
        port: int = 0,
        san_ips: list[str] | None = None,
        trip_db: Path | None = None,
        allow_source_sync: bool = False,
        enable_expense_create_v020: bool = False,
        op_timeout: float = 30.0,
        request_lock_timeout: float = 30.0,
        control_lock_timeout: float = 30.0,
        shutdown_drain_timeout: float = 5.0,
        cancel_wait_timeout: float = 10.0,
        handler_wait_timeout: float | None = None,
        before_commit_hook: Callable[[str], Any] | None = None,
        after_commit_hook: Callable[[str, str], Any] | None = None,
        mutation_hook: Callable[[str, str], None] | None = None,
    ) -> None:
        self.state_dir = state_dir.resolve()
        self.bind_host = bind_host
        self.shutdown_drain_timeout = max(0.0, float(shutdown_drain_timeout))
        self.cancel_wait_timeout = max(0.05, float(cancel_wait_timeout))
        self.handler_wait_timeout = (
            max(0.05, float(handler_wait_timeout))
            if handler_wait_timeout is not None
            else (max(float(control_lock_timeout), self.cancel_wait_timeout) + 2.0)
        )
        self._stop_lock = threading.Lock()
        self._listeners_stopped = False
        self._listeners_stopped_ts: float | None = None
        self._stop_completed = False
        self._drained_accum: dict[str, list[str]] = {
            "completed": [],
            "cancelled_tasks": [],
            "cancelled_rolled_back": [],
            "cancelled_after_commit": [],
            "cancelled_no_tx": [],
            "rolled_back_transactions": [],
            "failed": [],
        }
        self.last_shutdown_report: dict[str, Any] | None = None
        self._state_lock = _StateDirLock(self.state_dir / "server.lock")
        self._state_lock.acquire()
        self.lock_acquired_ts = time.time()
        self.exchange_bridge: _TripExchangeBridge | None = None
        self.lan_server: _QuietThreadingHTTPServer | None = None
        self.control_server: _QuietThreadingHTTPServer | None = None
        try:
            ips = [bind_host, *(san_ips or [])]
            self.cert_path, self.key_path, self.cert_sha256 = ensure_tls_identity(
                self.state_dir, ips
            )
            self.store = PairingStore(self.state_dir / "pairing.sqlite")
            self.coordinator = PairingCoordinator(
                self.store,
                self.cert_sha256,
                request_lock_timeout=request_lock_timeout,
                control_lock_timeout=control_lock_timeout,
                mutation_hook=mutation_hook,
            )
            self.exchange_bridge = (
                _TripExchangeBridge(
                    trip_db,
                    allow_source_sync=allow_source_sync,
                    enable_expense_create_v020=enable_expense_create_v020,
                    op_timeout=op_timeout,
                    shutdown_drain_timeout=self.shutdown_drain_timeout,
                    cancel_wait_timeout=self.cancel_wait_timeout,
                    before_commit_hook=before_commit_hook,
                    after_commit_hook=after_commit_hook,
                )
                if trip_db is not None
                else None
            )
            self.control_token = secrets.token_urlsafe(32)
            self.stop_event = threading.Event()

            lan_server = _QuietThreadingHTTPServer(
                (bind_host, port), _make_lan_handler(self.coordinator, self.exchange_bridge)
            )
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            tls_ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
            lan_server.socket = tls_ctx.wrap_socket(lan_server.socket, server_side=True)
            self.lan_server = lan_server

            self.control_server = _QuietThreadingHTTPServer(
                ("127.0.0.1", 0),
                _make_control_handler(
                    self.coordinator,
                    self.control_token,
                    self.stop_event,
                    self.exchange_bridge,
                    lan_host=self.bind_host,
                    lan_port_getter=lambda: int(lan_server.server_address[1]),
                ),
            )
            self.lan_port = int(self.lan_server.server_address[1])
            self.control_port = int(self.control_server.server_address[1])
            self._threads: list[threading.Thread] = []
        except BaseException:
            if self.control_server is not None:
                with suppress(Exception):
                    self.control_server.server_close()
            if self.lan_server is not None:
                with suppress(Exception):
                    self.lan_server.server_close()
            if self.exchange_bridge is not None:
                with suppress(Exception):
                    self.exchange_bridge.close()
            self._state_lock.release()
            raise

    def start(self) -> dict[str, Any]:
        assert self.lan_server is not None and self.control_server is not None
        control_info = {
            "control_host": "127.0.0.1",
            "control_port": self.control_port,
            "control_token": self.control_token,
            "lan_host": self.bind_host,
            "lan_port": self.lan_port,
            "cert_sha256": self.cert_sha256,
            "protocol": PROTOCOL_VERSION,
        }
        control_file = self.state_dir / "control.json"
        control_file.write_text(json.dumps(control_info, indent=2) + "\n", encoding="utf-8")
        _chmod_0600(control_file)

        for srv in (self.lan_server, self.control_server):
            t = threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
            )
            t.start()
            self._threads.append(t)
        return {
            "ok": True,
            "protocol": PROTOCOL_VERSION,
            "lan_host": self.bind_host,
            "lan_port": self.lan_port,
            "control_port": self.control_port,
            "cert_sha256": self.cert_sha256,
            "expense_create_v020_enabled": bool(
                self.exchange_bridge is not None and self.exchange_bridge.enable_expense_create_v020
            ),
        }

    def _merge_drain_result(self, res: dict[str, Any]) -> None:
        for key in self._drained_accum:
            self._drained_accum[key].extend(res.get(key) or [])

    def _build_exchange_summary(self, bridge_res: dict[str, Any] | None = None) -> dict[str, Any]:
        if bridge_res is None and self.exchange_bridge is not None:
            bridge_res = self.exchange_bridge.current_summary()
        extra = bridge_res or {}
        return {
            "completed": self._drained_accum["completed"] + list(extra.get("completed") or []),
            "cancelled_tasks": self._drained_accum["cancelled_tasks"]
            + list(extra.get("cancelled_tasks") or []),
            "cancelled_rolled_back": self._drained_accum["cancelled_rolled_back"]
            + list(extra.get("cancelled_rolled_back") or []),
            "cancelled_after_commit": self._drained_accum["cancelled_after_commit"]
            + list(extra.get("cancelled_after_commit") or []),
            "cancelled_no_tx": self._drained_accum["cancelled_no_tx"]
            + list(extra.get("cancelled_no_tx") or []),
            "rolled_back_transactions": self._drained_accum["rolled_back_transactions"]
            + list(extra.get("rolled_back_transactions") or []),
            "failed": self._drained_accum["failed"] + list(extra.get("failed") or []),
            "outcomes": list(extra.get("outcomes") or []),
            "inflight_remaining": int(extra.get("inflight_remaining", 0)),
            "in_transaction": bool(extra.get("in_transaction", False)),
        }

    def stop(self) -> dict[str, Any]:
        with self._stop_lock:
            if self._stop_completed:
                assert self.last_shutdown_report is not None
                return self.last_shutdown_report
            self.stop_event.set()
            stages: dict[str, float] = {}
            stage_order: list[str] = []
            first_attempt = not self._listeners_stopped
            try:
                # 1. Stop accepting new LAN and control requests immediately while keeping
                #    the bridge event loop alive and state_dir server.lock held.
                if not self._listeners_stopped:
                    for srv in (self.lan_server, self.control_server):
                        if srv is not None:
                            with suppress(Exception):
                                srv.shutdown()
                            with suppress(Exception):
                                srv.server_close()
                    for t in self._threads:
                        t.join(timeout=5.0)
                    (self.state_dir / "control.json").unlink(missing_ok=True)
                    self._listeners_stopped = True
                    self._listeners_stopped_ts = time.time()
                assert self._listeners_stopped_ts is not None
                stages["listeners_stopped"] = self._listeners_stopped_ts
                stage_order.append("listeners_stopped")

                # 2. Drain already-accepted business transactions and grant mutations.
                #    On the first stop attempt, allow a grace window for accepted handlers/tasks
                #    to finish naturally; retries proceed directly to cancel/recheck.
                if first_attempt:
                    grace_deadline = time.monotonic() + self.shutdown_drain_timeout
                    while time.monotonic() < grace_deadline:
                        lan_busy = (
                            self.lan_server.active_request_count(exclude_current=True) > 0
                            if self.lan_server is not None
                            else False
                        )
                        ctrl_busy = (
                            self.control_server.active_request_count(exclude_current=True) > 0
                            if self.control_server is not None
                            else False
                        )
                        bridge_busy = (
                            self.exchange_bridge.has_inflight()
                            if self.exchange_bridge is not None
                            else False
                        )
                        gate_busy = bool(self.coordinator.active_exchange_devices())
                        if not (lan_busy or ctrl_busy or bridge_busy or gate_busy):
                            break
                        time.sleep(0.02)

                # If any business task is still stuck past the grace window, cancel it and wait
                # until SQLite ROLLBACK (or post-commit unwind) + gate release complete.
                if self.exchange_bridge is not None and self.exchange_bridge.has_inflight():
                    res = self.exchange_bridge.drain_inflight(
                        grace_timeout=0.0, cancel_timeout=self.cancel_wait_timeout
                    )
                    self._merge_drain_result(res)

                # Wait for all already-accepted HTTP handlers (including any accepted
                # bind-exchange or revoke waiting behind a business tx) and device gates.
                wait_deadline = time.monotonic() + self.handler_wait_timeout
                while True:
                    if self.exchange_bridge is not None and self.exchange_bridge.has_inflight():
                        res = self.exchange_bridge.drain_inflight(
                            grace_timeout=0.0, cancel_timeout=self.cancel_wait_timeout
                        )
                        self._merge_drain_result(res)
                    lan_busy = (
                        self.lan_server.active_request_count(exclude_current=True) > 0
                        if self.lan_server is not None
                        else False
                    )
                    ctrl_busy = (
                        self.control_server.active_request_count(exclude_current=True) > 0
                        if self.control_server is not None
                        else False
                    )
                    gate_busy = bool(self.coordinator.active_exchange_devices())
                    if not (lan_busy or ctrl_busy or gate_busy):
                        break
                    if time.monotonic() >= wait_deadline:
                        raise RuntimeError(
                            "accepted HTTP handlers or grant mutations did not finish during "
                            f"shutdown (lan_busy={lan_busy}, ctrl_busy={ctrl_busy}, "
                            f"active_devices={self.coordinator.active_exchange_devices()})"
                        )
                    time.sleep(0.02)

                stages["tasks_drained"] = time.time()
                stage_order.append("tasks_drained")

                # 3. Only AFTER all accepted handlers, grant mutations, and business tasks
                #    have settled, close DB and event loop.
                bridge_res: dict[str, Any] | None = None
                if self.exchange_bridge is not None:
                    bridge_res = self.exchange_bridge.close()
                close_summary = self._build_exchange_summary(bridge_res)
                if not self.coordinator.wait_exchange_idle(timeout=2.0):
                    raise RuntimeError(
                        f"per-device exchange gate still busy after bridge close: "
                        f"{self.coordinator.active_exchange_devices()}"
                    )
                stages["loop_closed"] = time.time()
                stage_order.append("loop_closed")

                # 4. Only AFTER the event loop is closed, release the state_dir lock so a new
                #    instance can acquire it safely.
                self._state_lock.release()
                stages["lock_released"] = time.time()
                stage_order.append("lock_released")

                report = {
                    "event": "pairing_server_shutdown",
                    "ok": True,
                    "completed": True,
                    "error": None,
                    "pid": os.getpid(),
                    "stage_order": stage_order,
                    "stages": stages,
                    "lock_held": self._state_lock.is_held(),
                    "loop_closed": (
                        self.exchange_bridge.is_loop_closed()
                        if self.exchange_bridge is not None
                        else True
                    ),
                    "lan_active_requests": 0,
                    "control_active_requests": 0,
                    "active_devices": self.coordinator.active_exchange_devices(),
                    "exchange": close_summary,
                }
                self.last_shutdown_report = report
                self._stop_completed = True
                return report
            except BaseException as exc:
                self.last_shutdown_report = {
                    "event": "pairing_server_shutdown",
                    "ok": False,
                    "completed": False,
                    "error": str(exc),
                    "pid": os.getpid(),
                    "stage_order": stage_order,
                    "stages": stages,
                    "lock_held": self._state_lock.is_held(),
                    "loop_closed": (
                        self.exchange_bridge.is_loop_closed()
                        if self.exchange_bridge is not None
                        else True
                    ),
                    "lan_active_requests": (
                        self.lan_server.active_request_count(exclude_current=True)
                        if self.lan_server is not None
                        else 0
                    ),
                    "control_active_requests": (
                        self.control_server.active_request_count(exclude_current=True)
                        if self.control_server is not None
                        else 0
                    ),
                    "active_devices": self.coordinator.active_exchange_devices(),
                    "exchange": self._build_exchange_summary(),
                }
                raise


def pinned_https_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    expected_cert_sha256: str,
    body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    """Perform an HTTPS request verifying the peer certificate's exact DER SHA-256 pin."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    raw_sock = socket.create_connection((host, port), timeout=timeout)
    tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
    try:
        der = tls_sock.getpeercert(binary_form=True)
        if not der:
            raise ssl.SSLError("Peer presented no certificate")
        actual_sha = hashlib.sha256(der).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_cert_sha256.lower()):
            raise ssl.SSLError(
                f"Certificate pin mismatch: expected {expected_cert_sha256}, got {actual_sha}"
            )

        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        conn.sock = tls_sock
        req_headers = {"Host": f"{host}:{port}", **(headers or {})}
        payload: bytes | None = None
        if raw_body is not None:
            payload = raw_body
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
            req_headers["Content-Length"] = str(len(payload))
        elif body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json; charset=utf-8"
            req_headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw_resp = resp.read()
        return resp.status, json.loads(raw_resp.decode("utf-8"))
    finally:
        tls_sock.close()


def _control_call(
    state_dir: Path, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    info = json.loads((state_dir / "control.json").read_text(encoding="utf-8"))
    conn = http.client.HTTPConnection(info["control_host"], info["control_port"], timeout=5.0)
    headers = {"X-Control-Token": info["control_token"]}
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(Exception):
                reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Foreground LAN pairing prototype CLI.")
    sub = parser.add_subparsers(dest="action", required=True)

    serve_p = sub.add_parser("serve", help="Run foreground HTTPS pairing endpoint.")
    serve_p.add_argument("--state-dir", type=Path, required=True)
    serve_p.add_argument("--bind", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=0)
    serve_p.add_argument("--san-ip", action="append", default=[])
    serve_p.add_argument("--trip-db", type=Path, default=None)
    serve_p.add_argument(
        "--allow-source-sync",
        action="store_true",
        default=False,
        help="Internal: allow explicitly sync-enabled normal-app SQLite databases.",
    )
    serve_p.add_argument(
        "--enable-expense-create-v020",
        action="store_true",
        default=False,
        help=(
            "Opt-in: advertise and accept expense.create 0.2.0-candidate.2 ancestor-append "
            "over paired HTTPS for joint testing."
        ),
    )
    serve_p.add_argument("--open-pairing", action="store_true")
    serve_p.add_argument("--op-timeout", type=float, default=None)
    serve_p.add_argument("--shutdown-drain-timeout", type=float, default=None)

    open_p = sub.add_parser("open-pairing", help="Open a new single-use pairing session.")
    open_p.add_argument("--state-dir", type=Path, required=True)
    open_p.add_argument("--ttl", type=int, default=DEFAULT_PAIRING_TTL_SECONDS)

    app_p = sub.add_parser("approve", help="Approve a pending pairing request by SAS code.")
    app_p.add_argument("--state-dir", type=Path, required=True)
    app_p.add_argument("--request-id", required=True)
    app_p.add_argument("--sas-code", required=True)

    bind_p = sub.add_parser(
        "bind-exchange",
        help="Bind an active paired device to an authorized business identity and trip branch.",
    )
    bind_p.add_argument("--state-dir", type=Path, required=True)
    bind_p.add_argument("--device-id", required=True)
    bind_p.add_argument("--dataset-id", required=True)
    bind_p.add_argument("--source-device-id", required=True)
    bind_p.add_argument("--travel-id", required=True)
    bind_p.add_argument("--branch-id", required=True)
    bind_p.add_argument(
        "--allow-expense-snapshot",
        action="store_true",
        default=False,
        help="Explicitly grant independent full-branch read-only expense snapshot access.",
    )
    bind_p.add_argument(
        "--allow-itinerary-snapshot",
        action="store_true",
        default=False,
        help="Explicitly grant independent day-by-day read-only itinerary snapshot access.",
    )

    rev_p = sub.add_parser("revoke", help="Revoke a paired device immediately.")
    rev_p.add_argument("--state-dir", type=Path, required=True)
    rev_p.add_argument("--device-id", required=True)

    stat_p = sub.add_parser("status", help="Inspect paired devices and pending requests.")
    stat_p.add_argument("--state-dir", type=Path, required=True)

    stop_p = sub.add_parser("stop", help="Stop the running foreground server cleanly.")
    stop_p.add_argument("--state-dir", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.action == "serve":
        op_timeout = (
            args.op_timeout
            if args.op_timeout is not None
            and math.isfinite(args.op_timeout)
            and args.op_timeout > 0
            else _parse_positive_float_env("TRAVELFLOW_LAN_EXCHANGE_OP_TIMEOUT", 30.0)
        )
        shutdown_drain_timeout = (
            args.shutdown_drain_timeout
            if args.shutdown_drain_timeout is not None
            and math.isfinite(args.shutdown_drain_timeout)
            and args.shutdown_drain_timeout >= 0
            else _parse_positive_float_env("TRAVELFLOW_LAN_SHUTDOWN_DRAIN_TIMEOUT", 5.0)
        )
        env_pause_hook = _build_env_before_commit_hook() if args.trip_db is not None else None
        after_commit_hook = (
            (lambda kind, _version_id: env_pause_hook(kind)) if env_pause_hook is not None else None
        )
        try:
            srv = ForegroundPairingServer(
                args.state_dir,
                bind_host=args.bind,
                port=args.port,
                san_ips=args.san_ip,
                trip_db=args.trip_db,
                allow_source_sync=bool(args.allow_source_sync),
                enable_expense_create_v020=bool(args.enable_expense_create_v020),
                op_timeout=op_timeout,
                shutdown_drain_timeout=shutdown_drain_timeout,
                before_commit_hook=env_pause_hook,
                after_commit_hook=after_commit_hook,
            )
        except StateDirAlreadyLocked as exc:
            print(
                json.dumps({"ok": False, "error": "state_dir_already_locked", "detail": str(exc)}),
                file=sys.stderr,
                flush=True,
            )
            return 1
        except ValueError as exc:
            print(
                json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )
            return 1
        print(
            json.dumps(
                {
                    "event": "pairing_server_lock_acquired",
                    "pid": os.getpid(),
                    "ts": srv.lock_acquired_ts,
                    "state_dir": str(srv.state_dir),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
            flush=True,
        )
        info = srv.start()
        if args.open_pairing:
            info["pairing_session"] = srv.coordinator.open_pairing_session()
        print(json.dumps(info, ensure_ascii=False), flush=True)

        def _on_signal(_signum: int, _frame: Any) -> None:
            srv.stop_event.set()

        signal.signal(signal.SIGINT, _on_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _on_signal)
        try:
            while not srv.stop_event.wait(timeout=0.25):
                time.sleep(0.0)
        finally:
            last_error = None
            while True:
                try:
                    report = srv.stop()
                    break
                except Exception as exc:
                    report = srv.last_shutdown_report
                    if report is None or not report.get("lock_held"):
                        raise
                    if str(exc) != last_error:
                        print(json.dumps(report, ensure_ascii=False), file=sys.stderr, flush=True)
                        last_error = str(exc)
                    # The listeners have closed. The owning process must finish the retry.
                    time.sleep(1)
            print(json.dumps(report, ensure_ascii=False), file=sys.stderr, flush=True)
        return 0

    if args.action == "open-pairing":
        code, res = _control_call(
            args.state_dir, "POST", "/control/pairing/open", {"ttl_seconds": args.ttl}
        )
    elif args.action == "approve":
        code, res = _control_call(
            args.state_dir,
            "POST",
            "/control/pairing/approve",
            {"request_id": args.request_id, "sas_code": args.sas_code},
        )
    elif args.action == "bind-exchange":
        code, res = _control_call(
            args.state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": args.device_id,
                "dataset_id": args.dataset_id,
                "source_device_id": args.source_device_id,
                "travel_id": args.travel_id,
                "branch_id": args.branch_id,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": bool(args.allow_expense_snapshot),
                "can_read_itinerary_snapshot": bool(args.allow_itinerary_snapshot),
            },
        )
    elif args.action == "revoke":
        code, res = _control_call(
            args.state_dir, "POST", "/control/devices/revoke", {"device_id": args.device_id}
        )
    elif args.action == "status":
        code, res = _control_call(args.state_dir, "GET", "/control/status")
    else:
        code, res = _control_call(args.state_dir, "POST", "/control/stop", {})
    print(json.dumps(res, ensure_ascii=False))
    return 0 if code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
