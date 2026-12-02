"""Consistent read-only day-by-day itinerary snapshot for an authorized trip branch.

Contract candidate: travelflow.itinerary-day-snapshot-candidate 0.1.0-candidate.1
- Reads the real desktop trip SQLite database inside a single WAL read transaction
  so branch revision_id, revision_seq, plans.requirements.departure_date, and
  plans.itinerary.days come from the exact same committed snapshot even under
  concurrent itinerary edits.
- Preserves exact source day order and activity order, keeps existing times and
  places, and leaves missing dates/times as null (never inferred or fabricated).
- Never mutates the database and never grants mobile edit rights (mobile_editable=False).
- Explicitly reports coverage boundaries for omitted day/activity fields and excluded
  invalid activity records; fails closed on corrupt JSON or duplicate day numbers.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any, TypeGuard

import aiosqlite

from app.services.exchange_outbox import _sort_utf16
from app.services.exchange_receive import CANONICAL_PROFILE, _resolve_store_db_path
from app.storage.session_store import SessionStore

ITINERARY_SNAPSHOT_CONTRACT_ID = "travelflow.itinerary-day-snapshot-candidate"
ITINERARY_SNAPSHOT_CONTRACT_VERSION = "0.1.0-candidate.1"
MAX_SAFE_INTEGER = (1 << 53) - 1
MIN_SAFE_INTEGER = -MAX_SAFE_INTEGER

CLOCK_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ACTIVITY_KINDS = frozenset(
    {"attraction", "station", "hotel", "meal", "free_time", "transport", "other"}
)
PLACE_STATUSES = frozenset({"pending", "matched", "ambiguous", "not_found", "unavailable"})

SUPPORTED_DAY_FIELDS = ("day", "date", "title", "activities")
SUPPORTED_ACTIVITY_FIELDS = (
    "id",
    "title",
    "kind",
    "is_planning_origin",
    "start_time",
    "start_day_offset",
    "duration_minutes",
    "time_is_suggested",
    "place_name",
    "city",
    "address_hint",
    "place",
    "place_status",
    "notes",
)
_SUPPORTED_DAY_SOURCE_KEYS = frozenset({"day", "title", "activities"})
_SUPPORTED_ACTIVITY_SOURCE_KEYS = frozenset(SUPPORTED_ACTIVITY_FIELDS)
_SUPPORTED_PLACE_KEYS = frozenset({"id", "name", "address", "city", "district"})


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


def _is_exact_int(value: Any, *, minimum: int, maximum: int) -> TypeGuard[int]:
    return type(value) is int and minimum <= value <= maximum


def _check_safe_int(value: int) -> int:
    if type(value) is not int or not (MIN_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER):
        raise ValueError("integer_overflow")
    return value


def _compute_snapshot_sha256(snapshot_without_hash: dict[str, Any]) -> str:
    wrapped = {
        "canonical_profile": CANONICAL_PROFILE,
        "channel": "itinerary_snapshot",
        "intent": _sort_utf16(snapshot_without_hash),
    }
    encoded = json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_departure_date(raw_requirements: str | None) -> tuple[date | None, str | None]:
    if raw_requirements is None:
        return None, None
    parsed = _parse_strict_json(raw_requirements)
    if not isinstance(parsed, dict):
        raise ValueError("invalid_requirements_object")
    raw_dep = parsed.get("departure_date")
    if raw_dep is None:
        return None, None
    if not isinstance(raw_dep, str) or not ISO_DATE_RE.match(raw_dep):
        raise ValueError("invalid_departure_date")
    try:
        dep = date.fromisoformat(raw_dep)
    except ValueError as exc:
        raise ValueError("invalid_departure_date") from exc
    return dep, dep.isoformat()


def _is_non_empty_day_extra_field(key: str, value: Any) -> bool:
    """True when an out-of-scope DayPlan field carries a meaningful non-default value."""
    if key == "travel_mode":
        return value not in (None, "auto")
    if key in ("legs", "warnings", "schedule_notes"):
        return isinstance(value, list) and len(value) > 0
    if key in ("known_cost", "estimated_cost"):
        return isinstance(value, (int, float)) and type(value) is not bool and value != 0
    if key == "unknown_cost_count":
        return type(value) is int and value != 0
    if key in ("checked_at", "travel_minutes", "walking_meters", "replan_context", "linked_replan"):
        return value is not None
    return value is not None


def _is_non_empty_activity_extra_field(key: str, value: Any) -> bool:
    """True when an out-of-scope ScheduledActivity field carries a meaningful non-default value."""
    if key in ("cost_basis", "cost_source", "transport_cost_basis"):
        return value not in (None, "unknown")
    if key == "transport_mode":
        return value not in (None, "auto")
    if key == "progress":
        return value not in (None, "not_started")
    if key in ("candidates", "source_indices", "transport_source_indices"):
        return isinstance(value, list) and len(value) > 0
    if key == "match_reason":
        return isinstance(value, str) and value != ""
    if key == "is_context_anchor":
        return value is True
    if key in ("cost", "transport_minutes", "transport_cost", "progress_updated_at", "booking"):
        return value is not None
    return value is not None


def _project_place(raw_place: Any) -> tuple[dict[str, str] | None, list[str]]:
    if raw_place is None:
        return None, []
    if not isinstance(raw_place, dict):
        raise ValueError("invalid_place_object")
    pid = raw_place.get("id")
    name = raw_place.get("name")
    address = raw_place.get("address", "")
    city = raw_place.get("city", "")
    district = raw_place.get("district", "")
    if (
        not _is_non_empty_str(pid, max_len=256)
        or not _is_non_empty_str(name, max_len=256)
        or not isinstance(address, str)
        or len(address) > 500
        or not isinstance(city, str)
        or len(city) > 100
        or not isinstance(district, str)
        or len(district) > 100
    ):
        raise ValueError("invalid_place_object")

    omitted: set[str] = set()
    if raw_place.get("longitude") is not None or raw_place.get("latitude") is not None:
        omitted.add("place.coordinates")
    photos = raw_place.get("photos")
    if isinstance(photos, list) and len(photos) > 0:
        omitted.add("place.photos")
    for k, v in raw_place.items():
        if k in _SUPPORTED_PLACE_KEYS or k in ("longitude", "latitude", "photos"):
            continue
        if isinstance(v, str) and v == "":
            continue
        if v is not None:
            omitted.add(f"place.{k}")

    return (
        {
            "id": pid,
            "name": name,
            "address": address,
            "city": city,
            "district": district,
        },
        sorted(omitted),
    )


def _project_days_and_coverage(
    raw_itinerary: str | None,
    *,
    departure_date: date | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Project raw plans.itinerary JSON into ordered read-only days, summary, and coverage."""
    if raw_itinerary is None:
        raw_days: list[Any] = []
    else:
        parsed = _parse_strict_json(raw_itinerary)
        if not isinstance(parsed, dict):
            raise ValueError("invalid_itinerary_object")
        raw_days_val = parsed.get("days")
        if raw_days_val is None:
            raw_days = []
        elif isinstance(raw_days_val, list):
            raw_days = raw_days_val
        else:
            raise ValueError("invalid_days_list")

    days_out: list[dict[str, Any]] = []
    seen_day_numbers: set[int] = set()
    seen_activity_ids: set[str] = set()
    omitted_day_fields_all: set[str] = set()
    omitted_activity_fields_all: set[str] = set()
    excluded_activities: list[dict[str, Any]] = []
    empty_day_count = 0
    included_activity_count = 0
    missing_time_activity_count = 0

    for day_entry in raw_days:
        if not isinstance(day_entry, dict):
            raise ValueError("invalid_day_entry")
        day_num = day_entry.get("day")
        if not _is_exact_int(day_num, minimum=1, maximum=60) or day_num in seen_day_numbers:
            raise ValueError("invalid_day_number")
        seen_day_numbers.add(day_num)

        day_title = day_entry.get("title", "")
        if not isinstance(day_title, str) or len(day_title) > 200:
            raise ValueError("invalid_day_title")

        raw_acts = day_entry.get("activities")
        if raw_acts is None:
            raw_acts_list: list[Any] = []
        elif isinstance(raw_acts, list):
            raw_acts_list = raw_acts
        else:
            raise ValueError("invalid_activities_list")

        day_unsupported = sorted(
            key
            for key, val in day_entry.items()
            if key not in _SUPPORTED_DAY_SOURCE_KEYS and _is_non_empty_day_extra_field(key, val)
        )
        omitted_day_fields_all.update(day_unsupported)

        activities_out: list[dict[str, Any]] = []
        for idx, act in enumerate(raw_acts_list):
            if not isinstance(act, dict):
                excluded_activities.append(
                    {
                        "day": day_num,
                        "id": None,
                        "index": idx,
                        "reason": "invalid_activity_record",
                    }
                )
                continue

            aid = act.get("id")
            if not _is_non_empty_str(aid, max_len=256) or aid in seen_activity_ids:
                excluded_activities.append(
                    {
                        "day": day_num,
                        "id": aid if isinstance(aid, str) else None,
                        "index": idx,
                        "reason": "invalid_activity_record",
                    }
                )
                continue

            title = act.get("title")
            kind = act.get("kind", "other")
            is_origin = act.get("is_planning_origin", False)
            start_time = act.get("start_time")
            start_day_offset = act.get("start_day_offset", 0)
            duration_minutes = act.get("duration_minutes")
            time_is_suggested = act.get("time_is_suggested", True)
            place_name = act.get("place_name", "")
            city = act.get("city", "")
            address_hint = act.get("address_hint", "")
            place_status = act.get("place_status", "pending")
            notes = act.get("notes", "")

            if (
                not isinstance(title, str)
                or not (1 <= len(title) <= 100)
                or not title.strip()
                or not isinstance(kind, str)
                or kind not in ACTIVITY_KINDS
                or type(is_origin) is not bool
                or (
                    start_time is not None
                    and (not isinstance(start_time, str) or not CLOCK_TIME_RE.fullmatch(start_time))
                )
                or not _is_exact_int(start_day_offset, minimum=0, maximum=60)
                or (
                    duration_minutes is not None
                    and not _is_exact_int(duration_minutes, minimum=0, maximum=1440)
                )
                or type(time_is_suggested) is not bool
                or not isinstance(place_name, str)
                or len(place_name) > 200
                or not isinstance(city, str)
                or len(city) > 100
                or not isinstance(address_hint, str)
                or len(address_hint) > 300
                or not isinstance(place_status, str)
                or place_status not in PLACE_STATUSES
                or not isinstance(notes, str)
                or len(notes) > 2000
            ):
                excluded_activities.append(
                    {
                        "day": day_num,
                        "id": aid,
                        "index": idx,
                        "reason": "invalid_activity_record",
                    }
                )
                continue

            try:
                place_summary, place_omitted = _project_place(act.get("place"))
            except ValueError:
                excluded_activities.append(
                    {
                        "day": day_num,
                        "id": aid,
                        "index": idx,
                        "reason": "invalid_activity_record",
                    }
                )
                continue

            seen_activity_ids.add(aid)

            act_unsupported = sorted(
                {
                    *(
                        key
                        for key, val in act.items()
                        if key not in _SUPPORTED_ACTIVITY_SOURCE_KEYS
                        and _is_non_empty_activity_extra_field(key, val)
                    ),
                    *place_omitted,
                }
            )
            omitted_activity_fields_all.update(act_unsupported)

            if start_time is None:
                missing_time_activity_count += 1
            included_activity_count += 1

            activities_out.append(
                {
                    "id": aid,
                    "title": title,
                    "kind": kind,
                    "is_planning_origin": is_origin,
                    "start_time": start_time,
                    "start_day_offset": _check_safe_int(start_day_offset),
                    "duration_minutes": (
                        _check_safe_int(duration_minutes) if duration_minutes is not None else None
                    ),
                    "time_is_suggested": time_is_suggested,
                    "place_name": place_name,
                    "city": city,
                    "address_hint": address_hint,
                    "place": place_summary,
                    "place_status": place_status,
                    "notes": notes,
                    # Read-only snapshot NEVER grants mobile edit permission on any activity.
                    "mobile_editable": False,
                    "unsupported_fields": act_unsupported,
                }
            )

        if len(activities_out) == 0:
            empty_day_count += 1

        day_date = (
            (departure_date + timedelta(days=day_num - 1)).isoformat()
            if departure_date is not None
            else None
        )
        days_out.append(
            {
                "day": _check_safe_int(day_num),
                "date": day_date,
                "title": day_title,
                "activity_count": _check_safe_int(len(activities_out)),
                "activities": activities_out,
                "unsupported_fields": day_unsupported,
            }
        )

    is_complete_activity_set = len(excluded_activities) == 0
    omitted_day_sorted = sorted(omitted_day_fields_all)
    omitted_act_sorted = sorted(omitted_activity_fields_all)

    warnings: list[str] = []
    if excluded_activities:
        warnings.append("excluded_activities_present")
    for field_name in omitted_day_sorted:
        warnings.append(f"day_fields_omitted:{field_name}")
    for field_name in omitted_act_sorted:
        warnings.append(f"activity_fields_omitted:{field_name}")

    if excluded_activities:
        cov_status = "partial_activities"
    elif omitted_day_sorted or omitted_act_sorted:
        cov_status = "partial_fields"
    else:
        cov_status = "complete"

    summary: dict[str, int] = {
        "day_count": _check_safe_int(len(days_out)),
        "empty_day_count": _check_safe_int(empty_day_count),
        "total_activity_count": _check_safe_int(included_activity_count + len(excluded_activities)),
        "included_activity_count": _check_safe_int(included_activity_count),
        "excluded_activity_count": _check_safe_int(len(excluded_activities)),
        "missing_time_activity_count": _check_safe_int(missing_time_activity_count),
    }
    coverage: dict[str, Any] = {
        "status": cov_status,
        "is_complete_day_set": True,
        "is_complete_activity_set": is_complete_activity_set,
        "supported_day_fields": list(SUPPORTED_DAY_FIELDS),
        "supported_activity_fields": list(SUPPORTED_ACTIVITY_FIELDS),
        "omitted_day_fields": omitted_day_sorted,
        "omitted_activity_fields": omitted_act_sorted,
        "excluded_activities": excluded_activities,
        "warnings": warnings,
    }
    return days_out, summary, coverage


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


async def read_authorized_itinerary_snapshot(
    store: SessionStore,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    on_after_head_read: Callable[[str], Any] | Callable[[str], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Read a consistent point-in-time day-by-day read-only itinerary snapshot for one branch."""
    db_path = await _resolve_store_db_path(store)
    own_conn = db_path is not None
    ro_conn = await _open_readonly_connection(db_path) if db_path is not None else store._conn
    try:
        # Single WAL read transaction guarantees head version, plans.itinerary, and
        # plans.requirements come from the exact same committed database snapshot.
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
                "SELECT itinerary, requirements FROM plans WHERE version_id = ?", (revision_id,)
            )
            plan_row = await plan_cur.fetchone()
            if plan_row is None:
                return {"ok": False, "error": "invalid_target_state"}
            raw_itinerary = plan_row["itinerary"]
            raw_requirements = plan_row["requirements"]

            try:
                dep_date, dep_date_iso = _parse_departure_date(raw_requirements)
                days, summary, coverage = _project_days_and_coverage(
                    raw_itinerary, departure_date=dep_date
                )
            except (ValueError, OverflowError):
                return {"ok": False, "error": "invalid_target_state"}

            snapshot_body: dict[str, Any] = {
                "dataset_id": dataset_id,
                "travel_id": travel_id,
                "travel_title": str(sess_row["title"]),
                "branch_id": branch_id,
                "branch_title": str(br_row["title"]),
                "revision_id": revision_id,
                "revision_seq": revision_seq,
                "departure_date": dep_date_iso,
                "days": days,
                "summary": summary,
                "coverage": coverage,
            }
            snapshot_sha256 = _compute_snapshot_sha256(snapshot_body)
            return {
                "ok": True,
                "contract_id": ITINERARY_SNAPSHOT_CONTRACT_ID,
                "contract_version": ITINERARY_SNAPSHOT_CONTRACT_VERSION,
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
