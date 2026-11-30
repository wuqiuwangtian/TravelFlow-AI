"""Consistent read-only expense ledger snapshot for an authorized trip branch.

Contract candidate: travelflow.expense-snapshot-candidate 0.1.0-candidate.1
- Reads the real desktop trip SQLite database inside a single WAL read transaction
  so branch revision_id, revision_seq, expenses, adjustments, and origin receipts
  come from the exact same point-in-time snapshot even under concurrent writes.
- Reuses D1 strict JSON decoding (reject duplicate keys & non-standard constants)
  and Itinerary.ledger_summary integer-cent arithmetic (JS safe-integer bounded).
- Never mutates the database and never grants mobile edit rights (mobile_editable=False).
- Explicitly reports coverage boundaries when out-of-scope fields, adjustments, or
  non-CNY/unrepresentable expenses exist, preventing partial sums from masquerading
  as complete trip totals.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeGuard

import aiosqlite

from app.services.exchange_outbox import _resolve_received_origin_at_version, _sort_utf16
from app.services.exchange_receive import (
    CANONICAL_PROFILE,
    EXPENSE_CATEGORIES,
    _resolve_store_db_path,
)
from app.storage.session_store import SessionStore

SNAPSHOT_CONTRACT_ID = "travelflow.expense-snapshot-candidate"
SNAPSHOT_CONTRACT_VERSION = "0.1.0-candidate.1"
MAX_SAFE_INTEGER = (1 << 53) - 1
MIN_SAFE_INTEGER = -MAX_SAFE_INTEGER
MAX_AMOUNT_CENTS = 9_999_999_999

SUPPORTED_DISPLAY_FIELDS = (
    "id",
    "title",
    "amount_cents",
    "currency",
    "paid_on",
    "category",
    "notes",
    "created_at",
    "updated_at",
)
_SUPPORTED_FIELD_SET = frozenset(SUPPORTED_DISPLAY_FIELDS)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate_json_key:{key}")
        result[key] = value
    return result


def _reject_non_standard_constant(token: str) -> Any:
    raise ValueError(f"non_standard_json_constant:{token}")


def _parse_strict_json(raw: str) -> Any:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_standard_constant,
    )


def _is_non_empty_str(value: Any, *, max_len: int = 256) -> TypeGuard[str]:
    return isinstance(value, str) and 1 <= len(value) <= max_len


def _is_exact_positive_int(value: Any, *, maximum: int = MAX_AMOUNT_CENTS) -> TypeGuard[int]:
    return type(value) is int and 1 <= value <= maximum


def _check_safe_int(value: int) -> int:
    if type(value) is not int or not (MIN_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER):
        raise ValueError("integer_overflow")
    return value


def _is_non_empty_extra_field(key: str, value: Any) -> bool:
    """True when an out-of-scope expense field carries a meaningful non-default value."""
    if key == "receipt_ids":
        return isinstance(value, list) and len(value) > 0
    if key == "settles_budget":
        return value is True
    if key == "allow_shared_receipts":
        return value is True
    if key in ("day", "activity_id", "budget_item_id"):
        return value is not None
    # Any unknown extension field is always reported as omitted.
    return value is not None


def _compute_snapshot_sha256(snapshot_without_hash: dict[str, Any]) -> str:
    wrapped = {
        "canonical_profile": CANONICAL_PROFILE,
        "channel": "snapshot",
        "intent": _sort_utf16(snapshot_without_hash),
    }
    encoded = json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _summarize_adjustments(
    raw_adjustments: list[Any],
    *,
    included_amounts_by_id: dict[str, int],
    excluded_expense_currency_by_id: dict[str, str | None],
    has_excluded_expenses: bool,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Apply contracts/ledger-v1 adjustment summary rules without counting non-CNY/unknown as CNY.

    Currency attribution rules:
    - Explicit adjustment `currency`:
      * `"CNY"` is accepted ONLY if it does not reference an excluded non-CNY/invalid expense.
      * Any other non-empty string (except `"unknown"`) is excluded as `unsupported_currency`.
      * `null`, empty, `"unknown"`, or non-string is excluded as `unknown_currency`.
    - Omitted adjustment `currency` (legacy desktop ExpenseAdjustment schema):
      * References an included CNY expense -> proven CNY.
      * References an excluded expense -> inherits parent currency (`unsupported_currency`)
        or `unknown_currency` if parent currency is unavailable/invalid.
      * Unmatched `expense_id` in a mixed-currency branch (any excluded expense or any
        non-CNY/unknown adjustment) -> excluded as `unknown_currency`.
      * Unmatched `expense_id` in a pure-CNY branch -> legacy CNY per contracts/ledger-v1.
    """
    validated: list[tuple[dict[str, Any], str, str, int, str]] = []
    branch_has_non_cny_signal = has_excluded_expenses

    for entry in raw_adjustments:
        if not isinstance(entry, dict):
            raise ValueError("invalid_adjustment_entry")
        kind = entry.get("kind")
        status = entry.get("status")
        amount = entry.get("amount_cents")
        expense_id = entry.get("expense_id")
        if (
            kind not in ("refund", "reimbursement")
            or status not in ("pending", "received")
            or not _is_exact_positive_int(amount, maximum=MAX_SAFE_INTEGER)
            or not _is_non_empty_str(expense_id, max_len=256)
        ):
            raise ValueError("invalid_adjustment_entry")
        if "currency" in entry and entry["currency"] != "CNY":
            branch_has_non_cny_signal = True
        validated.append((entry, kind, status, amount, expense_id))

    refunded_cents = 0
    reimbursed_cents = 0
    pending_refund_cents = 0
    pending_reimbursement_cents = 0
    recovered: dict[str, int] = {}
    excluded_adjustments: list[dict[str, Any]] = []

    for entry, kind, status, amount, expense_id in validated:
        raw_id = entry.get("id")
        adj_id = raw_id if isinstance(raw_id, str) and raw_id else None

        exclude_reason: str | None = None
        exclude_currency: str | None = None

        if "currency" in entry:
            raw_cur = entry["currency"]
            if raw_cur == "CNY":
                if expense_id in excluded_expense_currency_by_id:
                    parent_cur = excluded_expense_currency_by_id[expense_id]
                    if (
                        isinstance(parent_cur, str)
                        and parent_cur.strip()
                        and parent_cur.strip().lower() != "unknown"
                    ):
                        exclude_reason = "currency_mismatch"
                        exclude_currency = parent_cur
                    else:
                        exclude_reason = "unknown_currency"
                        exclude_currency = None
            elif (
                isinstance(raw_cur, str)
                and raw_cur.strip()
                and raw_cur.strip().lower() != "unknown"
            ):
                exclude_reason = "unsupported_currency"
                exclude_currency = raw_cur
            else:
                exclude_reason = "unknown_currency"
                exclude_currency = raw_cur if isinstance(raw_cur, str) else None
        elif expense_id in included_amounts_by_id:
            pass  # Parent is a verified CNY expense.
        elif expense_id in excluded_expense_currency_by_id:
            parent_cur = excluded_expense_currency_by_id[expense_id]
            if (
                isinstance(parent_cur, str)
                and parent_cur.strip()
                and parent_cur.strip().lower() != "unknown"
            ):
                exclude_reason = "unsupported_currency"
                exclude_currency = parent_cur
            else:
                exclude_reason = "unknown_currency"
                exclude_currency = None
        elif branch_has_non_cny_signal:
            exclude_reason = "unknown_currency"
            exclude_currency = None

        if exclude_reason is not None:
            excluded_adjustments.append(
                {
                    "id": adj_id,
                    "expense_id": expense_id,
                    "kind": kind,
                    "status": status,
                    "reason": exclude_reason,
                    "currency": exclude_currency,
                }
            )
            continue

        if status == "received":
            if kind == "refund":
                refunded_cents = _check_safe_int(refunded_cents + amount)
            else:
                reimbursed_cents = _check_safe_int(reimbursed_cents + amount)
            recovered[expense_id] = _check_safe_int(recovered.get(expense_id, 0) + amount)
        elif kind == "refund":
            pending_refund_cents = _check_safe_int(pending_refund_cents + amount)
        else:
            pending_reimbursement_cents = _check_safe_int(pending_reimbursement_cents + amount)

    over_recovered_cents = 0
    for eid, paid in included_amounts_by_id.items():
        over = max(0, recovered.get(eid, 0) - paid)
        over_recovered_cents = _check_safe_int(over_recovered_cents + over)

    return (
        {
            "refunded_cents": refunded_cents,
            "reimbursed_cents": reimbursed_cents,
            "pending_refund_cents": pending_refund_cents,
            "pending_reimbursement_cents": pending_reimbursement_cents,
            "over_recovered_cents": over_recovered_cents,
        },
        excluded_adjustments,
    )


def _project_expenses_and_coverage(
    raw_itinerary: str | None,
    *,
    origins_by_id: dict[str, dict[str, str]],
    requesting_source_device_id: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Project raw plans.itinerary JSON into snapshot expenses, ledger_summary, and coverage."""
    if raw_itinerary is None:
        raw_expenses: list[Any] = []
        raw_adjustments: list[Any] = []
    else:
        parsed = _parse_strict_json(raw_itinerary)
        if not isinstance(parsed, dict):
            raise ValueError("invalid_itinerary_object")
        raw_expenses_val = parsed.get("expenses")
        raw_adjustments_val = parsed.get("adjustments")
        if raw_expenses_val is None:
            raw_expenses = []
        elif isinstance(raw_expenses_val, list):
            raw_expenses = raw_expenses_val
        else:
            raise ValueError("invalid_expenses_list")
        if raw_adjustments_val is None:
            raw_adjustments = []
        elif isinstance(raw_adjustments_val, list):
            raw_adjustments = raw_adjustments_val
        else:
            raise ValueError("invalid_adjustments_list")

    included: list[dict[str, Any]] = []
    included_amounts_by_id: dict[str, int] = {}
    excluded_expense_currency_by_id: dict[str, str | None] = {}
    excluded: list[dict[str, Any]] = []
    omitted_fields_all: set[str] = set()
    seen_ids: set[str] = set()
    included_cny_paid_cents = 0

    for idx, entry in enumerate(raw_expenses):
        if not isinstance(entry, dict):
            excluded.append({"id": None, "index": idx, "reason": "invalid_expense_record"})
            continue

        eid = entry.get("id")
        if not _is_non_empty_str(eid, max_len=256) or eid in seen_ids:
            excluded.append(
                {
                    "id": eid if isinstance(eid, str) else None,
                    "index": idx,
                    "reason": "invalid_expense_record",
                }
            )
            if isinstance(eid, str) and eid:
                excluded_expense_currency_by_id[eid] = None
            continue
        seen_ids.add(eid)

        # Desktop Expense omits currency (implicitly CNY); explicit non-CNY is out of v1 scope.
        raw_currency = entry.get("currency", "CNY")
        if not isinstance(raw_currency, str) or raw_currency != "CNY":
            cur_val = raw_currency if isinstance(raw_currency, str) else None
            excluded_expense_currency_by_id[eid] = cur_val
            excluded.append(
                {
                    "id": eid,
                    "reason": "unsupported_currency",
                    "currency": cur_val,
                }
            )
            continue

        title = entry.get("title")
        amount_cents = entry.get("amount_cents")
        category = entry.get("category", "other")
        notes = entry.get("notes", "")
        paid_on = entry.get("paid_on")
        created_at = entry.get("created_at")
        updated_at = entry.get("updated_at")

        if (
            not isinstance(title, str)
            or not (1 <= len(title) <= 100)
            or not title.strip()
            or not _is_exact_positive_int(amount_cents)
            or not isinstance(category, str)
            or category not in EXPENSE_CATEGORIES
            or not isinstance(notes, str)
            or len(notes) > 1000
            or (paid_on is not None and not _is_non_empty_str(paid_on, max_len=64))
            or (created_at is not None and not _is_non_empty_str(created_at, max_len=64))
            or (updated_at is not None and not _is_non_empty_str(updated_at, max_len=64))
        ):
            excluded_expense_currency_by_id[eid] = None
            excluded.append({"id": eid, "reason": "invalid_expense_record"})
            continue

        _check_safe_int(amount_cents)
        included_cny_paid_cents = _check_safe_int(included_cny_paid_cents + amount_cents)
        included_amounts_by_id[eid] = amount_cents

        item_unsupported = sorted(
            key
            for key, val in entry.items()
            if key not in _SUPPORTED_FIELD_SET and _is_non_empty_extra_field(key, val)
        )
        omitted_fields_all.update(item_unsupported)

        origin_rec = origins_by_id.get(eid)
        if origin_rec is None:
            origin_block: dict[str, Any] = {
                "source_kind": "desktop_local",
                "origin_operation": None,
            }
        elif (
            requesting_source_device_id is not None
            and origin_rec["source_device_id"] == requesting_source_device_id
        ):
            origin_block = {
                "source_kind": "mobile_self",
                "origin_operation": {
                    "dataset_id": origin_rec["dataset_id"],
                    "source_device_id": origin_rec["source_device_id"],
                    "operation_id": origin_rec["operation_id"],
                },
            }
        else:
            origin_block = {
                "source_kind": "mobile_other",
                "origin_operation": None,
            }

        included.append(
            {
                "id": eid,
                "title": title,
                "amount_cents": amount_cents,
                "currency": "CNY",
                "paid_on": paid_on,
                "category": category,
                "notes": notes,
                "created_at": created_at,
                "updated_at": updated_at,
                "origin": origin_block,
                # Read-only snapshot NEVER grants mobile edit permission on any item.
                "mobile_editable": False,
                "unsupported_fields": item_unsupported,
            }
        )

    adj_summary, excluded_adjustments = _summarize_adjustments(
        raw_adjustments,
        included_amounts_by_id=included_amounts_by_id,
        excluded_expense_currency_by_id=excluded_expense_currency_by_id,
        has_excluded_expenses=len(excluded) > 0,
    )
    has_adjustments = len(raw_adjustments) > 0
    is_complete_expense_set = len(excluded) == 0
    is_complete_adjustment_set = len(excluded_adjustments) == 0
    is_complete_trip_ledger = is_complete_expense_set and not has_adjustments
    is_complete_trip_total = is_complete_expense_set and is_complete_adjustment_set

    paid_cents: int | None = (
        _check_safe_int(included_cny_paid_cents) if is_complete_expense_set else None
    )
    if is_complete_adjustment_set:
        refunded_cents: int | None = _check_safe_int(adj_summary["refunded_cents"])
        reimbursed_cents: int | None = _check_safe_int(adj_summary["reimbursed_cents"])
        pending_refund_cents: int | None = _check_safe_int(adj_summary["pending_refund_cents"])
        pending_reimbursement_cents: int | None = _check_safe_int(
            adj_summary["pending_reimbursement_cents"]
        )
    else:
        # Never present partial CNY adjustment totals when foreign/unknown adjustments exist.
        refunded_cents = None
        reimbursed_cents = None
        pending_refund_cents = None
        pending_reimbursement_cents = None

    if is_complete_trip_total:
        net_exp = _check_safe_int(included_cny_paid_cents - adj_summary["refunded_cents"])
        net_out = _check_safe_int(net_exp - adj_summary["reimbursed_cents"])
        net_expense_cents: int | None = net_exp
        net_outlay_cents: int | None = net_out
        over_recovered_cents: int | None = _check_safe_int(adj_summary["over_recovered_cents"])
    else:
        net_expense_cents = None
        net_outlay_cents = None
        over_recovered_cents = None

    ledger_summary: dict[str, Any] = {
        "currency": "CNY",
        "total_expense_count": _check_safe_int(len(included) + len(excluded)),
        "included_expense_count": _check_safe_int(len(included)),
        "excluded_expense_count": _check_safe_int(len(excluded)),
        "excluded_adjustment_count": _check_safe_int(len(excluded_adjustments)),
        "included_cny_paid_cents": _check_safe_int(included_cny_paid_cents),
        "paid_cents": paid_cents,
        "refunded_cents": refunded_cents,
        "reimbursed_cents": reimbursed_cents,
        "pending_refund_cents": pending_refund_cents,
        "pending_reimbursement_cents": pending_reimbursement_cents,
        "net_expense_cents": net_expense_cents,
        "net_outlay_cents": net_outlay_cents,
        "over_recovered_cents": over_recovered_cents,
        "is_complete_trip_total": is_complete_trip_total,
    }

    # Final defensive sweep over every emitted integer field against JS safe-integer bounds.
    for key, val in ledger_summary.items():
        if key not in ("currency", "is_complete_trip_total") and val is not None:
            _check_safe_int(val)
    for item in included:
        _check_safe_int(item["amount_cents"])

    omitted_sorted = sorted(omitted_fields_all)
    warnings: list[str] = []
    if excluded:
        warnings.append("excluded_expenses_present")
    if excluded_adjustments:
        warnings.append("excluded_adjustments_present")
    if has_adjustments:
        warnings.append("adjustments_not_included")
    for field_name in omitted_sorted:
        warnings.append(f"expense_fields_omitted:{field_name}")

    if excluded:
        cov_status = "partial_expenses"
    elif has_adjustments:
        cov_status = "partial_ledger"
    elif omitted_sorted:
        cov_status = "partial_fields"
    else:
        cov_status = "complete"

    coverage: dict[str, Any] = {
        "status": cov_status,
        "is_complete_expense_set": is_complete_expense_set,
        "is_complete_adjustment_set": is_complete_adjustment_set,
        "is_complete_trip_ledger": is_complete_trip_ledger,
        "supported_display_fields": list(SUPPORTED_DISPLAY_FIELDS),
        "omitted_expense_fields": omitted_sorted,
        "excluded_expenses": excluded,
        "excluded_adjustments": excluded_adjustments,
        "has_adjustments": has_adjustments,
        "adjustment_count": _check_safe_int(len(raw_adjustments)),
        "adjustments_included": False,
        "warnings": warnings,
    }
    return included, ledger_summary, coverage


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


async def read_authorized_expense_snapshot(
    store: SessionStore,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    requesting_source_device_id: str | None = None,
    on_after_head_read: Callable[[str], Any] | Callable[[str], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Read a consistent point-in-time read-only expense snapshot for one authorized branch."""
    db_path = await _resolve_store_db_path(store)
    own_conn = db_path is not None
    ro_conn = await _open_readonly_connection(db_path) if db_path is not None else store._conn
    try:
        # Single WAL read transaction guarantees head version, plans.itinerary, and
        # origin receipts come from the exact same committed database snapshot.
        await ro_conn.execute("BEGIN")
        try:
            sess_cur = await ro_conn.execute(
                "SELECT id, title FROM sessions WHERE id = ?", (travel_id,)
            )
            sess_row = await sess_cur.fetchone()
            if sess_row is None:
                return {"ok": False, "error": "target_not_found"}

            br_cur = await ro_conn.execute(
                "SELECT id, title FROM branches WHERE id = ? AND session_id = ?",
                (branch_id, travel_id),
            )
            br_row = await br_cur.fetchone()
            if br_row is None:
                return {"ok": False, "error": "target_not_found"}

            head_cur = await ro_conn.execute(
                "SELECT id, seq FROM versions WHERE branch_id = ? ORDER BY seq DESC LIMIT 1",
                (branch_id,),
            )
            head_row = await head_cur.fetchone()
            if head_row is None:
                return {"ok": False, "error": "invalid_target_state"}
            revision_id = str(head_row["id"])
            try:
                revision_seq = _check_safe_int(int(head_row["seq"]))
            except ValueError:
                return {"ok": False, "error": "invalid_target_state"}

            if on_after_head_read is not None:
                hook_res = on_after_head_read(revision_id)
                if inspect.isawaitable(hook_res):
                    await hook_res

            plan_cur = await ro_conn.execute(
                "SELECT itinerary FROM plans WHERE version_id = ?", (revision_id,)
            )
            plan_row = await plan_cur.fetchone()
            if plan_row is None:
                return {"ok": False, "error": "invalid_target_state"}
            raw_itinerary = plan_row["itinerary"]

            # Pre-extract expense IDs strictly so birth provenance resolves inside the same tx.
            origins_by_id: dict[str, dict[str, str]] = {}
            if raw_itinerary is not None:
                try:
                    parsed_probe = _parse_strict_json(raw_itinerary)
                except ValueError:
                    return {"ok": False, "error": "invalid_target_state"}
                if not isinstance(parsed_probe, dict):
                    return {"ok": False, "error": "invalid_target_state"}
                raw_exp = parsed_probe.get("expenses")
                if raw_exp is not None and not isinstance(raw_exp, list):
                    return {"ok": False, "error": "invalid_target_state"}
                for item in raw_exp or []:
                    if isinstance(item, dict) and _is_non_empty_str(item.get("id"), max_len=256):
                        eid = str(item["id"])
                        origin = await _resolve_received_origin_at_version(
                            ro_conn,
                            session_id=travel_id,
                            branch_id=branch_id,
                            entity_id=eid,
                            at_version_id=revision_id,
                            dataset_id=dataset_id,
                        )
                        if origin is not None:
                            origins_by_id[eid] = origin

            try:
                expenses, ledger_summary, coverage = _project_expenses_and_coverage(
                    raw_itinerary,
                    origins_by_id=origins_by_id,
                    requesting_source_device_id=requesting_source_device_id,
                )
            except ValueError:
                return {"ok": False, "error": "invalid_target_state"}

            snapshot_body: dict[str, Any] = {
                "dataset_id": dataset_id,
                "travel_id": travel_id,
                "travel_title": str(sess_row["title"]),
                "branch_id": branch_id,
                "branch_title": str(br_row["title"]),
                "revision_id": revision_id,
                "revision_seq": revision_seq,
                "expenses": expenses,
                "ledger_summary": ledger_summary,
                "coverage": coverage,
            }
            snapshot_sha256 = _compute_snapshot_sha256(snapshot_body)
            return {
                "ok": True,
                "contract_id": SNAPSHOT_CONTRACT_ID,
                "contract_version": SNAPSHOT_CONTRACT_VERSION,
                "shared_contract_version": None,
                "access_mode": "read_only",
                "snapshot": {
                    **snapshot_body,
                    "snapshot_sha256": snapshot_sha256,
                },
            }
        finally:
            if ro_conn.in_transaction:
                await ro_conn.execute("ROLLBACK")
    finally:
        if own_conn:
            await ro_conn.close()
