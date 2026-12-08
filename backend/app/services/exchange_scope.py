"""Read-only authoritative exchange scope query for an authorized paired device.

Contract candidates:
- travelflow.exchange-scope-candidate 0.1.0-candidate.1 (legacy mobile protocol)
- travelflow.exchange-scope-candidate 0.1.0-candidate.2 (grant-version-bound exchange)
- Reads ONLY the single (travel_id, branch_id) bound to the authenticated paired
  device's active desktop grant inside a single read-only SQLite WAL transaction.
- Returns dataset_id, travel_id, travel_title, branch_id, branch_title,
  paired_device_id, source_device_id, explicit boolean permissions, optional
  monotonic grant_version (in 0.1.0-candidate.2), and a deterministic canonical
  SHA-256 digest (scope_sha256).
- Fails closed without leaking any other trip/branch information when the
  granted session is missing/archived or the granted branch is missing or has
  no committed head version/plan.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, TypeGuard

import aiosqlite

from app.services.exchange_outbox import _sort_utf16
from app.services.exchange_receive import (
    CANONICAL_PROFILE,
    EXPENSE_CREATE_VERSION_HEADER,
    MAX_CANONICAL_BYTES,
    MAX_RAW_BODY_BYTES,
)
from app.services.exchange_receive import (
    CONTRACT_VERSION as EXPENSE_CREATE_VERSION_V010,
)
from app.services.exchange_receive import (
    CONTRACT_VERSION_V020_CANDIDATE as EXPENSE_CREATE_VERSION_V020,
)

EXCHANGE_SCOPE_CONTRACT_ID = "travelflow.exchange-scope-candidate"
EXCHANGE_SCOPE_CONTRACT_VERSION = "0.1.0-candidate.1"
EXCHANGE_SCOPE_CONTRACT_VERSION_V2 = "0.1.0-candidate.2"
SUPPORTED_EXCHANGE_SCOPE_VERSIONS = frozenset(
    {EXCHANGE_SCOPE_CONTRACT_VERSION, EXCHANGE_SCOPE_CONTRACT_VERSION_V2}
)
GRANT_VERSION_RE = re.compile(r"^gv-[0-9a-f]{12}-[1-9][0-9]*$")
MAX_SAFE_INTEGER = (1 << 53) - 1
MIN_SAFE_INTEGER = -MAX_SAFE_INTEGER


def is_valid_grant_version(value: Any) -> TypeGuard[str]:
    """Return True iff value is a strictly formatted monotonic grant version token."""
    return isinstance(value, str) and len(value) <= 64 and bool(GRANT_VERSION_RE.match(value))


def _is_non_empty_str(value: Any, *, max_len: int = 256) -> TypeGuard[str]:
    return isinstance(value, str) and 1 <= len(value.strip()) <= max_len


def _check_safe_int(value: int) -> int:
    if type(value) is not int or not (MIN_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER):
        raise ValueError("integer_overflow")
    return value


def compute_scope_sha256(scope_without_hash: dict[str, Any]) -> str:
    """Compute canonical p1-host-intent-c14n-1 SHA-256 over a scope body without scope_sha256."""
    wrapped = {
        "canonical_profile": CANONICAL_PROFILE,
        "channel": "exchange_scope",
        "intent": _sort_utf16(scope_without_hash),
    }
    encoded = json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _open_readonly_connection(db_path: Path) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(
        f"{db_path.resolve().as_uri()}?mode=ro",
        uri=True,
        isolation_level=None,
        timeout=5.0,
    )
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA query_only=ON")
    await conn.execute("PRAGMA busy_timeout=5000")
    return conn


async def read_authorized_exchange_scope(
    db_path: Path,
    *,
    paired_device_id: str,
    source_device_id: str,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    can_write: bool,
    can_lookup_receipt: bool,
    can_read_expense_snapshot: bool,
    can_read_itinerary_snapshot: bool,
    contract_version: str = EXCHANGE_SCOPE_CONTRACT_VERSION,
    grant_version: str | None = None,
    enable_expense_create_v020: bool = False,
) -> dict[str, Any]:
    """Read authoritative read-only scope for one paired device's active desktop grant."""
    if contract_version not in SUPPORTED_EXCHANGE_SCOPE_VERSIONS:
        return {"ok": False, "error": "unsupported_scope_version"}
    if not all(
        _is_non_empty_str(v)
        for v in (paired_device_id, source_device_id, dataset_id, travel_id, branch_id)
    ):
        return {"ok": False, "error": "target_unavailable"}
    if not all(
        type(flag) is bool
        for flag in (
            can_write,
            can_lookup_receipt,
            can_read_expense_snapshot,
            can_read_itinerary_snapshot,
        )
    ):
        return {"ok": False, "error": "target_unavailable"}
    if contract_version == EXCHANGE_SCOPE_CONTRACT_VERSION_V2 and not is_valid_grant_version(
        grant_version
    ):
        return {"ok": False, "error": "target_unavailable"}

    ro_conn = await _open_readonly_connection(db_path)
    try:
        # Single WAL read transaction guarantees session status/title, branch title,
        # and branch head validity come from the exact same committed snapshot.
        await ro_conn.execute("BEGIN")
        try:
            sess_cur = await ro_conn.execute(
                "SELECT id, title, archived FROM sessions WHERE id = ?",
                (travel_id,),
            )
            sess_row = await sess_cur.fetchone()
            if sess_row is None:
                return {"ok": False, "error": "target_not_found"}
            if bool(sess_row["archived"]):
                return {"ok": False, "error": "target_unavailable"}
            travel_title = sess_row["title"]
            if not _is_non_empty_str(travel_title, max_len=512):
                return {"ok": False, "error": "target_unavailable"}

            br_cur = await ro_conn.execute(
                "SELECT id, title FROM branches WHERE id = ? AND session_id = ?",
                (branch_id, travel_id),
            )
            br_row = await br_cur.fetchone()
            if br_row is None:
                return {"ok": False, "error": "target_not_found"}
            branch_title = br_row["title"]
            if not _is_non_empty_str(branch_title, max_len=512):
                return {"ok": False, "error": "target_unavailable"}

            head_cur = await ro_conn.execute(
                "SELECT v.seq, p.version_id FROM versions v "
                "LEFT JOIN plans p ON p.version_id = v.id "
                "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                (branch_id,),
            )
            head_row = await head_cur.fetchone()
            if head_row is None or head_row["version_id"] is None:
                return {"ok": False, "error": "target_unavailable"}
            try:
                _check_safe_int(int(head_row["seq"]))
            except (ValueError, TypeError):
                return {"ok": False, "error": "target_unavailable"}

            scope_body: dict[str, Any] = {
                "paired_device_id": paired_device_id,
                "source_device_id": source_device_id,
                "dataset_id": dataset_id,
                "travel_id": travel_id,
                "travel_title": str(travel_title),
                "branch_id": branch_id,
                "branch_title": str(branch_title),
                "permissions": {
                    "can_write": can_write,
                    "can_lookup_receipt": can_lookup_receipt,
                    "can_read_expense_snapshot": can_read_expense_snapshot,
                    "can_read_itinerary_snapshot": can_read_itinerary_snapshot,
                },
            }
            if contract_version == EXCHANGE_SCOPE_CONTRACT_VERSION_V2:
                assert grant_version is not None
                scope_body["grant_version"] = grant_version
            scope_sha256 = compute_scope_sha256(scope_body)
            response: dict[str, Any] = {
                "ok": True,
                "contract_id": EXCHANGE_SCOPE_CONTRACT_ID,
                "contract_version": contract_version,
                "shared_contract_version": None,
                "access_mode": "read_only",
                "scope": {
                    **scope_body,
                    "scope_sha256": scope_sha256,
                },
            }
            if (
                contract_version == EXCHANGE_SCOPE_CONTRACT_VERSION_V2
                and enable_expense_create_v020
            ):
                response["capabilities"] = {
                    "expense_create_versions": [
                        EXPENSE_CREATE_VERSION_V010,
                        EXPENSE_CREATE_VERSION_V020,
                    ],
                    "expense_create_version_header": EXPENSE_CREATE_VERSION_HEADER,
                    "max_raw_body_bytes": MAX_RAW_BODY_BYTES,
                    "max_canonical_bytes": MAX_CANONICAL_BYTES,
                }
            return response
        finally:
            if ro_conn.in_transaction:
                await ro_conn.execute("ROLLBACK")
    finally:
        await ro_conn.close()
