"""Read-only stdlib classifier for desktop outbound expense corrections.

Classifies every persisted `exchange_outbound_operations` (`kind = 'expense.patch'`) row
against the pairing store's active grants and persisted grant history so management views
can distinguish:
- `deliverable`: owning device is still active and authorized on this target branch (may be
  temporarily offline or awaiting receipt confirmation; deliverable once reconnected).
- `undeliverable_revoked`: owning device has been revoked (whether queued before revoke or
  created by further desktop edits after revoke); cannot be delivered to the revoked device
  or mis-delivered to a newly paired device, while ledger/receipt/history stay preserved.
- `undeliverable_ungranted`: owning device is still active, but currently not authorized on
  this target branch (e.g. rebound to another branch or re-paired awaiting authorization).
- `unknown_origin`: legacy or unverifiable provenance, or no matching paired-device mapping
  in the pairing store; preserved and surfaced honestly without guessing delivery.
- `confirmed`: already confirmed by the mobile device (kept as permanent history).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _itinerary_has_expense(raw_itinerary: Any, entity_id: str) -> bool | None:
    """Return True/False if expense presence is verifiable, or None on invalid JSON."""
    if raw_itinerary is None:
        return False
    if not isinstance(raw_itinerary, str):
        return None
    try:
        parsed = json.loads(raw_itinerary)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    expenses = parsed.get("expenses")
    if expenses is None:
        return False
    if not isinstance(expenses, list):
        return None
    for item in expenses:
        if not isinstance(item, dict):
            return None
        if item.get("id") == entity_id:
            return True
    return False


def _find_expense_birth_version_id(
    conn: sqlite3.Connection,
    *,
    branch_id: str,
    entity_id: str,
    at_version_id: str,
) -> str | None:
    """Mirror `backend/app/services/exchange_outbox._find_expense_birth_version_id`."""
    target_row = conn.execute(
        "SELECT seq FROM versions WHERE id = ? AND branch_id = ?",
        (at_version_id, branch_id),
    ).fetchone()
    if target_row is None:
        return None
    target_seq = int(target_row["seq"])

    rows = conn.execute(
        "SELECT v.id, v.seq, p.version_id AS plan_version_id, p.itinerary "
        "FROM versions v "
        "LEFT JOIN plans p ON p.version_id = v.id "
        "WHERE v.branch_id = ? AND v.seq <= ? "
        "ORDER BY v.seq DESC",
        (branch_id, target_seq),
    ).fetchall()
    if not rows or str(rows[0]["id"]) != at_version_id:
        return None

    birth_version_id: str | None = None
    birth_seq: int | None = None
    expected_seq = target_seq
    saw_absent = False
    for idx, row in enumerate(rows):
        row_seq = int(row["seq"])
        if row_seq != expected_seq:
            return None
        if row["plan_version_id"] is None:
            return None
        present = _itinerary_has_expense(row["itinerary"], entity_id)
        if present is None:
            return None
        if idx == 0:
            if not present:
                return None
            birth_version_id = str(row["id"])
            birth_seq = row_seq
        elif present:
            birth_version_id = str(row["id"])
            birth_seq = row_seq
        else:
            saw_absent = True
            break
        expected_seq -= 1

    if birth_version_id is None or birth_seq is None:
        return None
    if not saw_absent and birth_seq != 1:
        return None
    return birth_version_id


def _resolve_received_origin_at_version(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    branch_id: str,
    entity_id: str,
    at_version_id: str,
    dataset_id: str | None = None,
) -> dict[str, str] | None:
    """Mirror `backend/app/services/exchange_outbox._resolve_received_origin_at_version`."""
    birth_version_id = _find_expense_birth_version_id(
        conn, branch_id=branch_id, entity_id=entity_id, at_version_id=at_version_id
    )
    if birth_version_id is None:
        return None

    sql = (
        "SELECT dataset_id, source_device_id, operation_id, session_id, branch_id, entity_id, "
        "       result_version_id "
        "FROM exchange_operation_receipts "
        "WHERE session_id = ? AND branch_id = ? AND entity_id = ? "
        "  AND result_version_id = ? "
        "  AND kind = 'expense.create' AND origin_direction = 'received'"
    )
    params: list[Any] = [session_id, branch_id, entity_id, birth_version_id]
    if dataset_id is not None:
        sql += " AND dataset_id = ?"
        params.append(dataset_id)
    sql += " LIMIT 2"

    matches = conn.execute(sql, params).fetchall()
    if len(matches) != 1:
        return None
    rec = matches[0]
    return {
        "dataset_id": str(rec["dataset_id"]),
        "travel_id": str(rec["session_id"]),
        "branch_id": str(rec["branch_id"]),
        "source_device_id": str(rec["source_device_id"]),
        "operation_id": str(rec["operation_id"]),
        "result_version_id": str(rec["result_version_id"]),
    }


def resolve_outbound_patch_owner_sync(
    conn: sqlite3.Connection, outbound_row: sqlite3.Row
) -> dict[str, str] | None:
    """Synchronous stdlib mirror of `exchange_outbox.resolve_outbound_patch_owner`."""
    if outbound_row["kind"] != "expense.patch":
        return None

    dataset_id = str(outbound_row["dataset_id"])
    session_id = str(outbound_row["session_id"])
    branch_id = str(outbound_row["branch_id"])
    entity_id = str(outbound_row["entity_id"])
    expected_revision_id = str(outbound_row["expected_revision_id"])
    source_revision_id = str(outbound_row["source_revision_id"])

    keys = outbound_row.keys()
    o_ds = outbound_row["origin_dataset_id"] if "origin_dataset_id" in keys else None
    o_dev = outbound_row["origin_source_device_id"] if "origin_source_device_id" in keys else None
    o_op = outbound_row["origin_operation_id"] if "origin_operation_id" in keys else None
    origin_parts = (o_ds, o_dev, o_op)
    has_any_origin = any(part is not None for part in origin_parts)
    if has_any_origin:
        if not all(isinstance(part, str) and part != "" for part in origin_parts):
            return None
        if o_ds != dataset_id:
            return None

    ver_rows = conn.execute(
        "SELECT id, seq FROM versions WHERE branch_id = ? AND id IN (?, ?)",
        (branch_id, expected_revision_id, source_revision_id),
    ).fetchall()
    ver_map = {str(r["id"]): int(r["seq"]) for r in ver_rows}
    if expected_revision_id not in ver_map or source_revision_id not in ver_map:
        return None
    if ver_map[source_revision_id] < ver_map[expected_revision_id]:
        return None

    resolved = _resolve_received_origin_at_version(
        conn,
        session_id=session_id,
        branch_id=branch_id,
        entity_id=entity_id,
        at_version_id=expected_revision_id,
        dataset_id=dataset_id,
    )
    if resolved is None:
        return None

    birth_at_source = _find_expense_birth_version_id(
        conn,
        branch_id=branch_id,
        entity_id=entity_id,
        at_version_id=source_revision_id,
    )
    if birth_at_source != resolved["result_version_id"]:
        return None

    if has_any_origin and (
        o_ds != resolved["dataset_id"]
        or o_dev != resolved["source_device_id"]
        or o_op != resolved["operation_id"]
    ):
        return None

    return {
        "dataset_id": resolved["dataset_id"],
        "travel_id": resolved["travel_id"],
        "branch_id": resolved["branch_id"],
        "source_device_id": resolved["source_device_id"],
        "origin_operation_id": resolved["operation_id"],
    }


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_patch_amount_cents(raw_command_json: Any) -> int | None:
    if not isinstance(raw_command_json, str) or not raw_command_json:
        return None
    try:
        parsed = json.loads(raw_command_json)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    patch = parsed.get("patch")
    if isinstance(patch, dict) and type(patch.get("amount_cents")) is int:
        return int(patch["amount_cents"])
    return None


def _lookup_expense_title(
    conn: sqlite3.Connection, *, revision_ids: tuple[str, ...], entity_id: str
) -> str | None:
    for rev_id in revision_ids:
        if not rev_id:
            continue
        row = conn.execute("SELECT itinerary FROM plans WHERE version_id = ?", (rev_id,)).fetchone()
        if row is None or not row["itinerary"]:
            continue
        try:
            itinerary = json.loads(row["itinerary"])
        except ValueError:
            continue
        if not isinstance(itinerary, dict):
            continue
        for exp in itinerary.get("expenses") or []:
            if isinstance(exp, dict) and exp.get("id") == entity_id:
                title = exp.get("title")
                if isinstance(title, str) and title.strip():
                    return title.strip()
    return None


def empty_outbound_summary() -> dict[str, int]:
    return {
        "total": 0,
        "pending_total": 0,
        "deliverable": 0,
        "deliverable_unsent": 0,
        "deliverable_verification_pending": 0,
        "undeliverable_revoked": 0,
        "undeliverable_revoked_before": 0,
        "undeliverable_revoked_after": 0,
        "undeliverable_ungranted": 0,
        "unknown_origin": 0,
        "confirmed": 0,
    }


def has_existing_source_device_history(
    trip_db: Path,
    *,
    dataset_id: str,
    source_device_id: str,
) -> bool:
    """Return True if ``trip_db`` already has persisted receipts or outbound rows for this source.

    Used to block newly paired devices from claiming an unmapped historical ``source_device_id``
    (for example from a device revoked in an older version before ``device_exchange_grant_history``
    existed). Fails closed (returns True) if an existing ``trip_db`` cannot be read cleanly.
    """
    if not trip_db.is_file():
        return False
    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=2000")
            tables = {
                str(r[0]) for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "exchange_operation_receipts" in tables:
                rec = db.execute(
                    "SELECT 1 FROM exchange_operation_receipts "
                    "WHERE dataset_id = ? AND source_device_id = ? "
                    "  AND origin_direction = 'received' LIMIT 1",
                    (dataset_id, source_device_id),
                ).fetchone()
                if rec is not None:
                    return True
            if "exchange_outbound_operations" in tables:
                ob_cols = {
                    str(r[1])
                    for r in db.execute(
                        "PRAGMA table_info(exchange_outbound_operations)"
                    ).fetchall()
                }
                if "origin_source_device_id" in ob_cols:
                    ob = db.execute(
                        "SELECT 1 FROM exchange_outbound_operations "
                        "WHERE dataset_id = ? AND origin_source_device_id = ? LIMIT 1",
                        (dataset_id, source_device_id),
                    ).fetchone()
                    if ob is not None:
                        return True
                    legacy_rows = db.execute(
                        "SELECT dataset_id, source_device_id, operation_id, kind, "
                        "       expected_revision_id, source_revision_id, session_id, branch_id, "
                        "       entity_id, origin_dataset_id, origin_source_device_id, "
                        "       origin_operation_id "
                        "FROM exchange_outbound_operations "
                        "WHERE dataset_id = ? AND kind = 'expense.patch' "
                        "  AND origin_source_device_id IS NULL",
                        (dataset_id,),
                    ).fetchall()
                else:
                    legacy_rows = db.execute(
                        "SELECT dataset_id, source_device_id, operation_id, kind, "
                        "       expected_revision_id, source_revision_id, session_id, branch_id, "
                        "       entity_id "
                        "FROM exchange_outbound_operations "
                        "WHERE dataset_id = ? AND kind = 'expense.patch'",
                        (dataset_id,),
                    ).fetchall()
                for row in legacy_rows:
                    owner = resolve_outbound_patch_owner_sync(db, row)
                    if owner is not None and owner["source_device_id"] == source_device_id:
                        return True
        return False
    except (sqlite3.Error, OSError, ValueError):
        return True


def classify_outbound_corrections(
    trip_db: Path,
    *,
    devices: list[dict[str, Any]],
    exchange_grants: list[dict[str, Any]],
    grant_history: list[dict[str, Any]],
    branch_id: str | None = None,
    travel_id: str | None = None,
    dataset_id: str | None = None,
    include_items: bool = True,
    max_items: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Read and classify outbound expense.patch rows against pairing & grant state (read-only)."""
    summary = empty_outbound_summary()
    items: list[dict[str, Any]] = []
    if not trip_db.is_file():
        return {
            "summary": summary,
            "items": items,
            "items_total": 0,
            "items_truncated": False,
        }

    devices_by_id: dict[str, dict[str, Any]] = {
        str(d["device_id"]): dict(d) for d in devices if d.get("device_id")
    }

    # Index active grants by exact delivery tuple (dataset, travel, branch, source_device_id).
    # Actual pull/confirm endpoints require BOTH active device AND can_write=True.
    active_writable_by_scope: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    active_readonly_by_scope: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    # Index active grants by (dataset_id, source_device_id) for rebound diagnostics.
    active_by_source: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for g in exchange_grants:
        pid = str(g.get("paired_device_id") or "")
        dev = devices_by_id.get(pid)
        if dev is None or dev.get("status") != "active":
            continue
        ds = str(g.get("dataset_id") or "")
        tid = str(g.get("travel_id") or "")
        bid = str(g.get("branch_id") or "")
        src = str(g.get("source_device_id") or "")
        if not (ds and tid and bid and src):
            continue
        can_write = bool(g.get("can_write"))
        enriched_grant = {
            **g,
            "paired_device_id": pid,
            "device_name": str(dev.get("device_name") or pid),
            "device_status": "active",
            "can_write": can_write,
        }
        if can_write:
            active_writable_by_scope.setdefault((ds, tid, bid, src), []).append(enriched_grant)
        else:
            active_readonly_by_scope.setdefault((ds, tid, bid, src), []).append(enriched_grant)
        active_by_source.setdefault((ds, src), []).append(enriched_grant)

    # Index historical grants by exact scope and by (dataset_id, source_device_id).
    history_by_scope: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    history_by_source: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for h in grant_history:
        ds = str(h.get("dataset_id") or "")
        tid = str(h.get("travel_id") or "")
        bid = str(h.get("branch_id") or "")
        src = str(h.get("source_device_id") or "")
        if not (ds and src):
            continue
        history_by_source.setdefault((ds, src), []).append(dict(h))
        if tid and bid:
            history_by_scope.setdefault((ds, tid, bid, src), []).append(dict(h))

    def _history_sort_key(entry: dict[str, Any]) -> tuple[str, int]:
        return (str(entry.get("ended_at") or ""), int(entry.get("id") or 0))

    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=2000")
            tables = {
                str(r[0]) for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "exchange_outbound_operations" not in tables:
                return {
                    "summary": summary,
                    "items": items,
                    "items_total": 0,
                    "items_truncated": False,
                }

            sessions_map: dict[str, tuple[str, bool]] = {}
            if "sessions" in tables:
                sessions_map = {
                    str(r["id"]): (str(r["title"]), bool(r["archived"]))
                    for r in db.execute("SELECT id, title, archived FROM sessions").fetchall()
                }
            branches_map: dict[tuple[str, str], str] = {}
            if "branches" in tables:
                branches_map = {
                    (str(r["session_id"]), str(r["id"])): str(r["title"])
                    for r in db.execute("SELECT id, session_id, title FROM branches").fetchall()
                }

            ob_cols = {
                str(r[1])
                for r in db.execute("PRAGMA table_info(exchange_outbound_operations)").fetchall()
            }
            opt_cols = (
                "origin_dataset_id",
                "origin_source_device_id",
                "origin_operation_id",
                "confirmed_mobile_revision_id",
                "confirmed_effect",
                "confirmed_at",
                "last_error",
            )
            select_opt = ", ".join(c if c in ob_cols else f"NULL AS {c}" for c in opt_cols)
            where_clauses = ["kind = 'expense.patch'"]
            params: list[Any] = []
            if dataset_id is not None:
                where_clauses.append("dataset_id = ?")
                params.append(dataset_id)
            if travel_id is not None:
                where_clauses.append("session_id = ?")
                params.append(travel_id)
            if branch_id is not None:
                where_clauses.append("branch_id = ?")
                params.append(branch_id)
            sql = (
                "SELECT dataset_id, source_device_id, operation_id, kind, raw_command_json, "
                "       expected_revision_id, source_revision_id, session_id, branch_id, "
                f"       entity_id, delivery_state, created_at, updated_at, {select_opt} "
                "FROM exchange_outbound_operations "
                f"WHERE {' AND '.join(where_clauses)} "
                "ORDER BY created_at ASC, operation_id ASC"
            )
            rows = db.execute(sql, params).fetchall()

            for row in rows:
                row_ds = str(row["dataset_id"])
                row_tid = str(row["session_id"])
                row_bid = str(row["branch_id"])
                row_eid = str(row["entity_id"])
                row_state = str(row["delivery_state"])
                created_at = str(row["created_at"])
                updated_at = str(row["updated_at"])

                sess_meta = sessions_map.get(row_tid) if include_items else None
                travel_title = (
                    f"{sess_meta[0]}（已归档）"
                    if (sess_meta is not None and sess_meta[1])
                    else (sess_meta[0] if sess_meta is not None else row_tid)
                )
                branch_title = (
                    branches_map.get((row_tid, row_bid), row_bid) if include_items else row_bid
                )
                expense_title = (
                    _lookup_expense_title(
                        db,
                        revision_ids=(
                            str(row["source_revision_id"]),
                            str(row["expected_revision_id"]),
                        ),
                        entity_id=row_eid,
                    )
                    if include_items
                    else None
                )
                amount_cents = (
                    _extract_patch_amount_cents(row["raw_command_json"]) if include_items else None
                )

                owner = resolve_outbound_patch_owner_sync(db, row)
                owner_src = owner["source_device_id"] if owner is not None else None
                origin_op_id = owner["origin_operation_id"] if owner is not None else None

                # Resolve target device metadata (active writable, active readonly, then history).
                target_device_id: str | None = None
                target_device_name: str | None = None
                target_device_status: str | None = None
                revoked_at: str | None = None
                queued_timing: str | None = None

                scope_key = (
                    (owner["dataset_id"], owner["travel_id"], owner["branch_id"], owner_src)
                    if owner is not None and owner_src is not None
                    else None
                )
                src_key = (
                    (owner["dataset_id"], owner_src)
                    if owner is not None and owner_src is not None
                    else None
                )
                matched_writable = active_writable_by_scope.get(scope_key, []) if scope_key else []
                matched_readonly = active_readonly_by_scope.get(scope_key, []) if scope_key else []
                matched_hist = sorted(
                    (history_by_scope.get(scope_key, []) if scope_key else [])
                    or (history_by_source.get(src_key, []) if src_key else []),
                    key=_history_sort_key,
                )
                matched_active_other_branch = (
                    active_by_source.get(src_key, [])
                    if (src_key and not matched_writable and not matched_readonly)
                    else []
                )

                def _resolve_revoked_match(
                    hist_entries: list[dict[str, Any]] = matched_hist,
                    other_branch_active: list[dict[str, Any]] = matched_active_other_branch,
                ) -> dict[str, Any] | None:
                    for entry in reversed(hist_entries):
                        pid = str(entry.get("paired_device_id") or "")
                        dev = devices_by_id.get(pid)
                        if dev is not None and dev.get("status") == "revoked":
                            return entry
                        if entry.get("end_reason") == "revoked" and not other_branch_active:
                            return entry
                    return None

                if row_state == "confirmed":
                    classification = "confirmed"
                    deliverable = False
                    reason = "confirmed"
                    matched_any_active = matched_writable or matched_readonly
                    if matched_any_active:
                        g0 = matched_any_active[0]
                        target_device_id = g0["paired_device_id"]
                        target_device_name = g0["device_name"]
                        target_device_status = "active"
                    elif matched_hist:
                        last_h = matched_hist[-1]
                        pid = str(last_h.get("paired_device_id") or "")
                        dev = devices_by_id.get(pid)
                        target_device_id = pid or None
                        target_device_name = str(
                            (dev.get("device_name") if dev else None)
                            or last_h.get("device_name")
                            or pid
                        )
                        target_device_status = str(dev.get("status")) if dev else None
                        if dev and dev.get("status") == "revoked":
                            revoked_at = str(dev.get("revoked_at") or last_h.get("ended_at") or "")
                    summary["confirmed"] += 1
                elif owner is None:
                    classification = "unknown_origin"
                    deliverable = False
                    reason = "origin_unverifiable"
                    summary["unknown_origin"] += 1
                elif matched_writable:
                    classification = "deliverable"
                    deliverable = True
                    reason = "device_authorized_offline_or_pending"
                    g0 = matched_writable[0]
                    target_device_id = g0["paired_device_id"]
                    target_device_name = g0["device_name"]
                    target_device_status = "active"
                    summary["deliverable"] += 1
                    if row_state == "verification_pending":
                        summary["deliverable_verification_pending"] += 1
                    else:
                        summary["deliverable_unsent"] += 1
                elif matched_readonly:
                    # Active grant exists on this exact branch, but can_write=False so pull/confirm
                    # are rejected with 403 unauthorized -> NOT deliverable!
                    classification = "undeliverable_ungranted"
                    deliverable = False
                    reason = "write_permission_disabled"
                    g0 = matched_readonly[0]
                    target_device_id = g0["paired_device_id"]
                    target_device_name = g0["device_name"]
                    target_device_status = "active"
                    summary["undeliverable_ungranted"] += 1
                else:
                    rev_entry = _resolve_revoked_match()
                    if rev_entry is not None:
                        classification = "undeliverable_revoked"
                        deliverable = False
                        reason = "device_revoked"
                        pid = str(rev_entry.get("paired_device_id") or "")
                        dev = devices_by_id.get(pid)
                        target_device_id = pid or None
                        target_device_name = str(
                            (dev.get("device_name") if dev else None)
                            or rev_entry.get("device_name")
                            or pid
                        )
                        target_device_status = str(dev.get("status")) if dev else "revoked"
                        revoked_at = (
                            str(
                                (dev.get("revoked_at") if dev and dev.get("revoked_at") else None)
                                or rev_entry.get("ended_at")
                                or ""
                            )
                            or None
                        )
                        c_dt = _parse_iso_utc(created_at)
                        r_dt = _parse_iso_utc(revoked_at)
                        if c_dt is not None and r_dt is not None:
                            queued_timing = "after_revoke" if c_dt > r_dt else "before_revoke"
                            if queued_timing == "after_revoke":
                                summary["undeliverable_revoked_after"] += 1
                            else:
                                summary["undeliverable_revoked_before"] += 1
                        summary["undeliverable_revoked"] += 1
                    elif matched_active_other_branch or matched_hist:
                        classification = "undeliverable_ungranted"
                        deliverable = False
                        if matched_active_other_branch:
                            g0 = matched_active_other_branch[0]
                            target_device_id = g0["paired_device_id"]
                            target_device_name = g0["device_name"]
                            target_device_status = "active"
                            reason = "device_rebound"
                        else:
                            last_h = matched_hist[-1]
                            pid = str(last_h.get("paired_device_id") or "")
                            dev = devices_by_id.get(pid)
                            target_device_id = pid or None
                            target_device_name = str(
                                (dev.get("device_name") if dev else None)
                                or last_h.get("device_name")
                                or pid
                            )
                            target_device_status = str(dev.get("status")) if dev else None
                            reason = (
                                "device_repaired_ungranted"
                                if last_h.get("end_reason") == "repaired"
                                else "device_rebound"
                            )
                        summary["undeliverable_ungranted"] += 1
                    else:
                        classification = "unknown_origin"
                        deliverable = False
                        reason = "device_mapping_unknown"
                        summary["unknown_origin"] += 1

                summary["total"] += 1
                if classification != "confirmed":
                    summary["pending_total"] += 1

                if include_items:
                    items.append(
                        {
                            "operation_id": str(row["operation_id"]),
                            "dataset_id": row_ds,
                            "travel_id": row_tid,
                            "travel_title": travel_title,
                            "branch_id": row_bid,
                            "branch_title": branch_title,
                            "entity_id": row_eid,
                            "expense_title": expense_title,
                            "amount_cents": amount_cents,
                            "expected_revision_id": str(row["expected_revision_id"]),
                            "source_revision_id": str(row["source_revision_id"]),
                            "delivery_state": row_state,
                            "classification": classification,
                            "deliverable": deliverable,
                            "reason": reason,
                            "queued_timing": queued_timing,
                            "owner_source_device_id": owner_src,
                            "origin_operation_id": origin_op_id,
                            "target_device_id": target_device_id,
                            "target_device_name": target_device_name,
                            "target_device_status": target_device_status,
                            "revoked_at": revoked_at,
                            "confirmed_mobile_revision_id": (
                                str(row["confirmed_mobile_revision_id"])
                                if row["confirmed_mobile_revision_id"]
                                else None
                            ),
                            "confirmed_at": (
                                str(row["confirmed_at"]) if row["confirmed_at"] else None
                            ),
                            "created_at": created_at,
                            "updated_at": updated_at,
                        }
                    )
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {
            "summary": empty_outbound_summary(),
            "items": [],
            "items_total": 0,
            "items_truncated": False,
        }

    items_total = summary["total"]
    if not include_items:
        return {
            "summary": summary,
            "items": [],
            "items_total": items_total,
            "items_truncated": items_total > 0,
        }

    safe_offset = max(0, int(offset))
    items_truncated = False
    if max_items is not None:
        safe_limit = max(0, int(max_items))
        if safe_offset == 0 and len(items) > safe_limit:
            # Prioritize non-confirmed items so pending/revoked/unknown records are never crowded
            # out by large confirmed history logs.
            non_confirmed = [it for it in items if it["classification"] != "confirmed"]
            confirmed = [it for it in items if it["classification"] == "confirmed"]
            if len(non_confirmed) >= safe_limit:
                items = non_confirmed[:safe_limit]
            else:
                remaining = safe_limit - len(non_confirmed)
                items = non_confirmed + confirmed[-remaining:] if remaining > 0 else non_confirmed
            items_truncated = True
        else:
            sliced = items[safe_offset : safe_offset + safe_limit]
            items_truncated = safe_offset > 0 or (safe_offset + len(sliced)) < items_total
            items = sliced
    elif safe_offset > 0:
        items = items[safe_offset:]
        items_truncated = True

    return {
        "summary": summary,
        "items": items,
        "items_total": items_total,
        "items_truncated": items_truncated,
    }
