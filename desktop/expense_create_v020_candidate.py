"""Isolated SQLite reference executor & verifier for expense-create 0.2.0-candidate.1.

Reference implementation for candidate review only (does not mutate production desktop/LAN
sync paths or frozen 0.1.0 contracts).

Verifies ancestor-based independent CNY expense append when mobile submits an original
`expense.create` command built against an older revision `R0` on the same authorized
`(dataset_id, travel_id, branch_id)`:
- Preserves original command bytes, operation key, and `expected_revision_id` on retries.
- Enforces strict version selection (`0.1.0` legacy strict-head vs `0.2.0-candidate.1`
  ancestor-append vs `unsupported_contract_version` fail-closed).
- Proves an unbroken ancestor chain from `current_head` back to `expected_revision_id` on
  the exact same `(dataset_id, travel_id, branch_id)`.
- Rejects when `target.entity_id` exists at head (`entity_exists`) OR was created/deleted
  in any intervening revision between `expected_revision_id` and `current_head`
  (`entity_history_conflict`), or when the 2000-expense branch cap is reached.
- Serializes concurrent duplicate submissions in a single `BEGIN IMMEDIATE` transaction so
  at most one commit occurs and retries / concurrent duplicates receive the identical receipt
  distinguishing `base_revision_id`, `applied_onto_revision_id`, and `result_revision_id`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from desktop.expense_executor import (
    Rejected as FormalV010Rejected,
)
from desktop.expense_executor import (
    _validate_expense_create_capabilities as formal_validate_v010_capabilities,
)
from desktop.expense_executor import (
    canonicalize_intent as formal_canonicalize_v010,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUNDLE_DIR = REPO_ROOT / "contracts" / "expense-create-v0.2.0-candidate.1"

CONTRACT_ID = "travelflow.expense-create-candidate"
CONTRACT_VERSION = "0.2.0-candidate.1"
LEGACY_CONTRACT_VERSION = "0.1.0"
VERSION_HEADER = "X-Exchange-Expense-Create-Version"
CANONICAL_PROFILE = "p1-host-intent-c14n-1"
CONTROL_PROFILE = "p1-host-control-1"
QUERY_PROFILE = "p1-host-query-1"
MAX_CANONICAL_BYTES = 65536
MAX_BRANCH_EXPENSES = 2000

OPERATION_KEYS = frozenset({"dataset_id", "source_device_id", "operation_id"})
TARGET_KEYS = frozenset({"travel_id", "branch_id", "entity_id"})
PAYLOAD_KEYS = frozenset(
    {
        "title",
        "amount_cents",
        "currency",
        "paid_on",
        "category",
        "day",
        "activity_id",
        "notes",
        "receipt_ids",
        "allow_shared_receipts",
        "budget_item_id",
        "settles_budget",
    }
)
ALLOWED_CATEGORIES = frozenset({"transport", "lodging", "meal", "ticket", "shopping", "other"})
REQUIRED_BUNDLE_FILES = frozenset(
    {
        "SPEC.md",
        "canonical-digests.json",
        "normative-vectors.json",
        "result-mapping.json",
    }
)


class CreateV020Rejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CreateV020Scope:
    dataset_id: str
    authorized_devices: frozenset[str]
    authorized_targets: frozenset[tuple[str, str]]
    can_write: bool = True
    can_lookup_receipt: bool = True
    can_read_expense_snapshot: bool = False
    can_read_itinerary_snapshot: bool = False


def resolve_requested_version(
    header_values: list[str] | None = None,
) -> tuple[str | None, str | None]:
    """Negotiate expense.create contract version from X-Exchange-Expense-Create-Version header.

    - Header omitted -> legacy `0.1.0` (strict current-head equality, no behavior drift).
    - Single header `"0.1.0"` -> legacy `0.1.0`.
    - Single header `"0.2.0-candidate.1"` -> ancestor-append candidate.
    - Empty, duplicate, or unknown header -> fail-closed `unsupported_contract_version`.
    """
    if not header_values:
        return LEGACY_CONTRACT_VERSION, None
    if len(header_values) != 1:
        return None, "unsupported_contract_version"
    val = header_values[0].strip() if isinstance(header_values[0], str) else ""
    if val in (LEGACY_CONTRACT_VERSION, CONTRACT_VERSION):
        return val, None
    return None, "unsupported_contract_version"


def canonicalize_create_intent(raw: bytes, channel: str) -> tuple[dict[str, Any], bytes, str]:
    """Delegate strictly to formal 0.1.0 parser/canonicalizer for byte-for-byte parity."""
    if not isinstance(raw, (bytes, bytearray)):
        raise CreateV020Rejected("encoding")
    try:
        return formal_canonicalize_v010(bytes(raw), channel)
    except FormalV010Rejected as exc:
        raise CreateV020Rejected(exc.code) from exc


def _validate_unlinked_cny_payload(payload: dict[str, Any]) -> None:
    """Delegate strictly to formal 0.1.0 unlinked CNY expense payload validator."""
    try:
        formal_validate_v010_capabilities(payload)
    except FormalV010Rejected as exc:
        raise CreateV020Rejected(exc.code) from exc


def _reserve_store(db: sqlite3.Connection) -> bool:
    """Attempt BEGIN IMMEDIATE; return False on SQLITE_BUSY / SQLITE_LOCKED."""
    try:
        db.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return False
        raise


REF_SCHEMA = """
CREATE TABLE trips (
    dataset_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (dataset_id, travel_id)
);

CREATE TABLE branches (
    dataset_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    head_revision_id TEXT NOT NULL,
    head_seq INTEGER NOT NULL,
    PRIMARY KEY (dataset_id, travel_id, branch_id)
);

CREATE TABLE revisions (
    dataset_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    parent_revision_id TEXT,
    seq INTEGER NOT NULL,
    trigger TEXT NOT NULL,
    itinerary_json TEXT NOT NULL,
    expenses_json TEXT NOT NULL,
    touched_entities_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (dataset_id, travel_id, branch_id, revision_id)
);

CREATE TABLE exchange_receipts (
    dataset_id TEXT NOT NULL,
    source_device_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    canonical_profile TEXT NOT NULL,
    intent_sha256 TEXT NOT NULL,
    canonical_intent_json TEXT NOT NULL,
    effect TEXT NOT NULL,
    merge_mode TEXT NOT NULL,
    base_revision_id TEXT NOT NULL,
    applied_onto_revision_id TEXT NOT NULL,
    result_revision_id TEXT NOT NULL,
    travel_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    origin_direction TEXT NOT NULL DEFAULT 'received',
    committed_at TEXT NOT NULL,
    PRIMARY KEY (dataset_id, source_device_id, operation_id)
);
"""


def init_reference_source_db(
    db_path: Path,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    initial_revision_id: str,
    initial_itinerary: dict[str, Any],
    initial_expenses: list[dict[str, Any]],
    extra_branches: list[dict[str, Any]] | None = None,
    archived: bool = False,
) -> None:
    """Create a standalone reference desktop source DB with explicit parent_revision_id links."""
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(REF_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO trips(dataset_id, travel_id, archived) VALUES (?, ?, ?)",
            (dataset_id, travel_id, 1 if archived else 0),
        )
        db.execute(
            "INSERT INTO branches(dataset_id, travel_id, branch_id, head_revision_id, head_seq) "
            "VALUES (?, ?, ?, ?, 1)",
            (dataset_id, travel_id, branch_id, initial_revision_id),
        )
        db.execute(
            "INSERT INTO revisions("
            "dataset_id, travel_id, branch_id, revision_id, parent_revision_id, seq, trigger, "
            "itinerary_json, expenses_json, touched_entities_json"
            ") VALUES (?, ?, ?, ?, NULL, 1, 'initial', ?, ?, '[]')",
            (
                dataset_id,
                travel_id,
                branch_id,
                initial_revision_id,
                json.dumps(initial_itinerary, ensure_ascii=False),
                json.dumps(initial_expenses, ensure_ascii=False),
            ),
        )
        for extra in extra_branches or []:
            e_tid = extra.get("travel_id", travel_id)
            db.execute(
                "INSERT OR IGNORE INTO trips(dataset_id, travel_id, archived) VALUES (?, ?, ?)",
                (dataset_id, e_tid, 1 if extra.get("archived") else 0),
            )
            db.execute(
                "INSERT INTO branches("
                "dataset_id, travel_id, branch_id, head_revision_id, head_seq"
                ") VALUES (?, ?, ?, ?, 1)",
                (dataset_id, e_tid, extra["branch_id"], extra["revision_id"]),
            )
            db.execute(
                "INSERT INTO revisions("
                "dataset_id, travel_id, branch_id, revision_id, parent_revision_id, seq, trigger, "
                "itinerary_json, expenses_json, touched_entities_json"
                ") VALUES (?, ?, ?, ?, NULL, 1, 'initial', ?, ?, '[]')",
                (
                    dataset_id,
                    e_tid,
                    extra["branch_id"],
                    extra["revision_id"],
                    json.dumps(extra.get("itinerary", initial_itinerary), ensure_ascii=False),
                    json.dumps(extra.get("expenses", []), ensure_ascii=False),
                ),
            )
        db.execute("COMMIT")


def append_desktop_revision(
    db_path: Path,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    new_revision_id: str,
    trigger: str,
    itinerary_patch: dict[str, Any] | None = None,
    add_expenses: list[dict[str, Any]] | None = None,
    delete_entity_ids: list[str] | None = None,
    parent_override: str | None = None,
    advance_head: bool = True,
) -> str:
    """Append a desktop revision (itinerary edit, expense create/delete, or side-branch test)."""
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        br = db.execute(
            "SELECT head_revision_id, head_seq FROM branches "
            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
            (dataset_id, travel_id, branch_id),
        ).fetchone()
        assert br is not None
        parent_id = parent_override if parent_override is not None else str(br["head_revision_id"])
        src_rev = db.execute(
            "SELECT itinerary_json, expenses_json FROM revisions "
            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ? AND revision_id = ?",
            (dataset_id, travel_id, branch_id, str(br["head_revision_id"])),
        ).fetchone()
        assert src_rev is not None
        itinerary = json.loads(src_rev["itinerary_json"])
        if itinerary_patch:
            itinerary.update(itinerary_patch)
        expenses = list(json.loads(src_rev["expenses_json"]))
        touched: list[dict[str, str]] = []
        for item in add_expenses or []:
            expenses.append(dict(item))
            touched.append({"entity_id": str(item["id"]), "action": "create"})
        if delete_entity_ids:
            del_set = set(delete_entity_ids)
            expenses = [e for e in expenses if e["id"] not in del_set]
            for eid in delete_entity_ids:
                touched.append({"entity_id": str(eid), "action": "delete"})
        next_seq = int(br["head_seq"]) + 1
        db.execute(
            "INSERT INTO revisions("
            "dataset_id, travel_id, branch_id, revision_id, parent_revision_id, seq, trigger, "
            "itinerary_json, expenses_json, touched_entities_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                dataset_id,
                travel_id,
                branch_id,
                new_revision_id,
                parent_id,
                next_seq,
                trigger,
                json.dumps(itinerary, ensure_ascii=False),
                json.dumps(expenses, ensure_ascii=False),
                json.dumps(touched, ensure_ascii=False),
            ),
        )
        if advance_head:
            db.execute(
                "UPDATE branches SET head_revision_id = ?, head_seq = ? "
                "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                (new_revision_id, next_seq, dataset_id, travel_id, branch_id),
            )
        db.execute("COMMIT")
        return new_revision_id


def _authorize(
    scope: CreateV020Scope,
    op: dict[str, Any],
    *,
    require_write: bool,
    target: dict[str, Any] | None = None,
) -> None:
    if require_write and not scope.can_write:
        raise CreateV020Rejected("unauthorized")
    if not require_write and not scope.can_lookup_receipt:
        raise CreateV020Rejected("unauthorized")
    if op["dataset_id"] != scope.dataset_id:
        raise CreateV020Rejected("unauthorized")
    if op["source_device_id"] not in scope.authorized_devices:
        raise CreateV020Rejected("unauthorized")
    if target is not None and (target["travel_id"], target["branch_id"]) not in (
        scope.authorized_targets
    ):
        raise CreateV020Rejected("unauthorized")


def _format_receipt(row: sqlite3.Row, *, contract_version: str) -> dict[str, Any]:
    base = {
        "operation": {
            "dataset_id": row["dataset_id"],
            "source_device_id": row["source_device_id"],
            "operation_id": row["operation_id"],
        },
        "kind": row["kind"],
        "canonical_profile": row["canonical_profile"],
        "intent_sha256": row["intent_sha256"],
        "effect": row["effect"],
        "result_revision_id": row["result_revision_id"],
        "travel_id": row["travel_id"],
        "branch_id": row["branch_id"],
        "entity_id": row["entity_id"],
        "origin_direction": row["origin_direction"],
    }
    if contract_version == CONTRACT_VERSION:
        base["merge_mode"] = row["merge_mode"]
        base["base_revision_id"] = row["base_revision_id"]
        base["applied_onto_revision_id"] = row["applied_onto_revision_id"]
    return base


def _prove_ancestor_chain(
    db: sqlite3.Connection,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    head_revision_id: str,
    expected_revision_id: str,
) -> list[sqlite3.Row] | None:
    """Prove head_revision_id has an acyclic lineage to root containing expected_revision_id.

    Always walks the full parent chain back to root (parent_revision_id IS NULL) so cycles or
    broken links anywhere behind head_revision_id—including cycles containing expected_revision_id—
    fail closed as unprovable_ancestor.
    """
    rows = db.execute(
        "SELECT revision_id, parent_revision_id, seq, expenses_json, touched_entities_json "
        "FROM revisions WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
        (dataset_id, travel_id, branch_id),
    ).fetchall()
    by_id = {str(r["revision_id"]): r for r in rows}
    if head_revision_id not in by_id or expected_revision_id not in by_id:
        return None

    lineage: list[sqlite3.Row] = []
    seen: set[str] = set()
    expected_idx: int | None = None
    cursor: str | None = head_revision_id
    while cursor is not None:
        if cursor in seen:
            return None  # Cycle anywhere in branch lineage -> unprovable history
        seen.add(cursor)
        row = by_id.get(cursor)
        if row is None:
            return None  # Missing intermediate link -> unprovable history
        if cursor == expected_revision_id:
            expected_idx = len(lineage)
        lineage.append(row)
        parent = row["parent_revision_id"]
        cursor = None if parent is None else str(parent)

    if expected_idx is None:
        return None  # Reached root without encountering expected_revision_id
    intervening = lineage[:expected_idx]
    intervening.reverse()
    return intervening


def receive_expense_create_v020(
    db_path: Path,
    raw_command: bytes,
    *,
    scope: CreateV020Scope,
    version_headers: list[str] | None = None,
    result_revision_id: str | None = None,
    before_commit_hook: Any = None,
    drop_reply_after_commit: bool = False,
) -> dict[str, Any]:
    """Reference receiver implementing version-negotiated 0.1.0 vs 0.2.0-candidate.1."""
    contract_version, ver_err = resolve_requested_version(version_headers)
    if ver_err is not None or contract_version is None:
        return {"ok": False, "error": ver_err or "unsupported_contract_version"}

    try:
        if not scope.can_write:
            raise CreateV020Rejected("unauthorized")
        cmd, canonical_bytes, digest = canonicalize_create_intent(raw_command, "control")
        op = cmd["operation"]
        target = cmd["target"]
        _authorize(scope, op, require_write=True, target=target)
    except CreateV020Rejected as err:
        return {"ok": False, "error": err.code, "contract_version": contract_version}

    canonical_text = canonical_bytes.decode("utf-8")
    with closing(sqlite3.connect(db_path, timeout=15.0, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        try:
            # 1. Verify trip exists & is not archived, and branch exists on this dataset/trip.
            trip = db.execute(
                "SELECT archived FROM trips WHERE dataset_id = ? AND travel_id = ?",
                (op["dataset_id"], target["travel_id"]),
            ).fetchone()
            br = db.execute(
                "SELECT head_revision_id, head_seq FROM branches "
                "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                (op["dataset_id"], target["travel_id"], target["branch_id"]),
            ).fetchone()
            if trip is None or int(trip["archived"]) != 0 or br is None:
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": "unauthorized",
                    "contract_version": contract_version,
                }

            # 2. Durable receipt lookup FIRST (idempotent replay or intent_conflict).
            existing = db.execute(
                "SELECT * FROM exchange_receipts "
                "WHERE dataset_id = ? AND source_device_id = ? AND operation_id = ?",
                (op["dataset_id"], op["source_device_id"], op["operation_id"]),
            ).fetchone()
            if existing is not None:
                db.execute("ROLLBACK")
                if (
                    existing["intent_sha256"] == digest
                    and existing["canonical_intent_json"] == canonical_text
                ):
                    return {
                        "ok": True,
                        "replayed": True,
                        "state": "committed",
                        "contract_version": contract_version,
                        "receipt": _format_receipt(existing, contract_version=contract_version),
                    }
                return {
                    "ok": False,
                    "error": "intent_conflict",
                    "contract_version": contract_version,
                }

            # 3. Validate unlinked independent CNY expense payload capabilities & fields.
            try:
                _validate_unlinked_cny_payload(cmd["payload"])
            except CreateV020Rejected as err:
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": err.code,
                    "contract_version": contract_version,
                }

            current_head_id = str(br["head_revision_id"])
            current_head_seq = int(br["head_seq"])
            expected_rev_id = str(cmd["expected_revision_id"])

            # 4. Baseline check:
            #    - Legacy 0.1.0: strict current_head equality ONLY.
            #    - Candidate 0.2.0-candidate.1: fast_forward OR provable same-branch ancestor chain.
            if contract_version == LEGACY_CONTRACT_VERSION:
                if current_head_id != expected_rev_id:
                    db.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "error": "baseline_conflict",
                        "current_revision_id": current_head_id,
                        "contract_version": contract_version,
                    }
                merge_mode = "fast_forward"
                intervening: list[sqlite3.Row] = []
            else:
                chain = _prove_ancestor_chain(
                    db,
                    dataset_id=op["dataset_id"],
                    travel_id=target["travel_id"],
                    branch_id=target["branch_id"],
                    head_revision_id=current_head_id,
                    expected_revision_id=expected_rev_id,
                )
                if chain is None:
                    db.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "error": "unprovable_ancestor",
                        "current_revision_id": current_head_id,
                        "contract_version": contract_version,
                    }
                merge_mode = "fast_forward" if len(chain) == 0 else "ancestor_append"
                intervening = chain

            head_rev = db.execute(
                "SELECT itinerary_json, expenses_json FROM revisions "
                "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ? AND revision_id = ?",
                (op["dataset_id"], target["travel_id"], target["branch_id"], current_head_id),
            ).fetchone()
            base_rev = db.execute(
                "SELECT expenses_json FROM revisions "
                "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ? AND revision_id = ?",
                (op["dataset_id"], target["travel_id"], target["branch_id"], expected_rev_id),
            ).fetchone()
            if head_rev is None or base_rev is None:
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": "invalid_target_state",
                    "contract_version": contract_version,
                }

            head_expenses = list(json.loads(head_rev["expenses_json"]))
            base_expenses = list(json.loads(base_rev["expenses_json"]))
            entity_id = str(target["entity_id"])

            # 5. Entity uniqueness & intervening history guard (no create or delete of entity_id).
            if any(e["id"] == entity_id for e in head_expenses):
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": "entity_exists",
                    "contract_version": contract_version,
                }
            if any(e["id"] == entity_id for e in base_expenses):
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": "entity_history_conflict",
                    "contract_version": contract_version,
                }
            for rev_row in intervening:
                rev_expenses = json.loads(rev_row["expenses_json"])
                rev_touched = json.loads(rev_row["touched_entities_json"] or "[]")
                if any(e["id"] == entity_id for e in rev_expenses) or any(
                    t.get("entity_id") == entity_id and t.get("action") in ("create", "delete")
                    for t in rev_touched
                ):
                    db.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "error": "entity_history_conflict",
                        "contract_version": contract_version,
                    }

            # 6. Branch expense capacity check (<= 2000).
            if len(head_expenses) >= MAX_BRANCH_EXPENSES:
                db.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error": "expense_limit_exceeded",
                    "contract_version": contract_version,
                }

            # 7. Atomically append expense onto current_head & persist 3-revision receipt.
            payload = cmd["payload"]
            head_expenses.append(
                {
                    "id": entity_id,
                    "title": payload["title"],
                    "amount_cents": payload["amount_cents"],
                    "currency": payload["currency"],
                    "category": payload["category"],
                    "notes": payload["notes"],
                }
            )
            new_rev_id = result_revision_id or f"rev-{uuid.uuid4().hex[:12]}"
            next_seq = current_head_seq + 1
            now_utc = datetime.now(UTC).isoformat()

            db.execute(
                "INSERT INTO revisions("
                "dataset_id, travel_id, branch_id, revision_id, parent_revision_id, seq, trigger, "
                "itinerary_json, expenses_json, touched_entities_json"
                ") VALUES (?, ?, ?, ?, ?, ?, 'exchange_receive', ?, ?, ?)",
                (
                    op["dataset_id"],
                    target["travel_id"],
                    target["branch_id"],
                    new_rev_id,
                    current_head_id,
                    next_seq,
                    head_rev["itinerary_json"],
                    json.dumps(head_expenses, ensure_ascii=False),
                    json.dumps([{"entity_id": entity_id, "action": "create"}], ensure_ascii=False),
                ),
            )
            db.execute(
                "UPDATE branches SET head_revision_id = ?, head_seq = ? "
                "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                (new_rev_id, next_seq, op["dataset_id"], target["travel_id"], target["branch_id"]),
            )
            db.execute(
                "INSERT INTO exchange_receipts("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, effect, merge_mode, base_revision_id, "
                "applied_onto_revision_id, result_revision_id, travel_id, branch_id, entity_id, "
                "origin_direction, committed_at"
                ") VALUES (?, ?, ?, 'expense.create', ?, ?, ?, 'changed', ?, ?, ?, ?, ?, ?, ?, "
                "'received', ?)",
                (
                    op["dataset_id"],
                    op["source_device_id"],
                    op["operation_id"],
                    CANONICAL_PROFILE,
                    digest,
                    canonical_text,
                    merge_mode,
                    expected_rev_id,
                    current_head_id,
                    new_rev_id,
                    target["travel_id"],
                    target["branch_id"],
                    entity_id,
                    now_utc,
                ),
            )
            row = db.execute(
                "SELECT * FROM exchange_receipts "
                "WHERE dataset_id = ? AND source_device_id = ? AND operation_id = ?",
                (op["dataset_id"], op["source_device_id"], op["operation_id"]),
            ).fetchone()
            if before_commit_hook is not None:
                before_commit_hook()
            db.execute("COMMIT")
            if drop_reply_after_commit:
                raise ConnectionResetError("simulated_dropped_reply_after_commit")
            assert row is not None
            return {
                "ok": True,
                "replayed": False,
                "state": "committed",
                "contract_version": contract_version,
                "receipt": _format_receipt(row, contract_version=contract_version),
            }
        except ConnectionResetError:
            raise
        except Exception:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise


def lookup_create_receipt_v020(
    db_path: Path,
    raw_query: bytes,
    *,
    scope: CreateV020Scope,
    version_headers: list[str] | None = None,
    busy_timeout_ms: int = 0,
) -> dict[str, Any]:
    """Reference receipt.lookup handler supporting 0.1.0 and 0.2.0-candidate.1.

    Acquires BEGIN IMMEDIATE before reporting not_found_at_settled_read so in-flight write
    transactions return unknown / storage_busy instead of a premature negative answer.
    """
    contract_version, ver_err = resolve_requested_version(version_headers)
    if ver_err is not None or contract_version is None:
        return {"ok": False, "error": ver_err or "unsupported_contract_version"}

    try:
        if not scope.can_lookup_receipt:
            raise CreateV020Rejected("unauthorized")
        query, _, _ = canonicalize_create_intent(raw_query, "receipt-query")
        op = query["operation"]
        _authorize(scope, op, require_write=False)
    except CreateV020Rejected as err:
        return {"ok": False, "error": err.code, "contract_version": contract_version}

    timeout_s = max(0.0, busy_timeout_ms / 1000.0)
    with closing(sqlite3.connect(db_path, timeout=timeout_s, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute(f"PRAGMA busy_timeout={max(0, int(busy_timeout_ms))}")
        if not _reserve_store(db):
            return {
                "ok": True,
                "state": "unknown",
                "reason": "storage_busy",
                "contract_version": contract_version,
            }
        try:
            row = db.execute(
                "SELECT * FROM exchange_receipts "
                "WHERE dataset_id = ? AND source_device_id = ? AND operation_id = ?",
                (op["dataset_id"], op["source_device_id"], op["operation_id"]),
            ).fetchone()
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")

    if row is None:
        return {
            "ok": True,
            "state": "not_found_at_settled_read",
            "receipt": None,
            "contract_version": contract_version,
        }
    if (row["travel_id"], row["branch_id"]) not in scope.authorized_targets:
        return {
            "ok": False,
            "error": "unauthorized",
            "contract_version": contract_version,
        }
    return {
        "ok": True,
        "state": "committed",
        "contract_version": contract_version,
        "receipt": _format_receipt(row, contract_version=contract_version),
    }


INVALID_INPUT_ERRORS = frozenset(
    {
        "encoding",
        "json",
        "unicode",
        "duplicate_key",
        "resource_number",
        "integer_range",
        "type",
        "shape",
        "identity",
        "unsupported_profile",
        "unsupported_command",
        "canonical_bytes",
        "invalid_field",
    }
)


def _classify_outcome(raw: dict[str, Any], action: str) -> str:
    if action in ("lookup", "lookup_under_write_lock"):
        if raw.get("ok") is True and raw.get("state") == "committed":
            return "lookup_committed"
        if raw.get("ok") is True and raw.get("state") == "not_found_at_settled_read":
            return "lookup_not_found"
        if (
            raw.get("ok") is True
            and raw.get("state") == "unknown"
            and raw.get("reason") == "storage_busy"
        ):
            return "lookup_unknown_busy"
        err = raw.get("error")
        if err == "unsupported_contract_version":
            return "rejected_unsupported_contract_version"
        if err == "unauthorized":
            return "rejected_unauthorized"
        if err in INVALID_INPUT_ERRORS:
            return "rejected_invalid_input"
        return f"unexpected:{raw}"
    if raw.get("ok") is True and raw.get("state") == "committed":
        if raw.get("replayed") is True:
            return "replayed_committed"
        mode = (raw.get("receipt") or {}).get("merge_mode")
        if mode == "ancestor_append":
            return "committed_ancestor_append"
        return "committed_fast_forward"
    err = raw.get("error")
    mapping = {
        "baseline_conflict": "rejected_baseline_conflict_legacy",
        "unprovable_ancestor": "rejected_unprovable_ancestor",
        "entity_exists": "rejected_entity_exists",
        "entity_history_conflict": "rejected_entity_history_conflict",
        "intent_conflict": "rejected_intent_conflict",
        "expense_limit_exceeded": "rejected_expense_limit_exceeded",
        "unsupported_capability": "rejected_unsupported_capability",
        "unsupported_contract_version": "rejected_unsupported_contract_version",
        "unauthorized": "rejected_unauthorized",
    }
    if err in mapping:
        return mapping[err]
    if err in INVALID_INPUT_ERRORS:
        return "rejected_invalid_input"
    return f"unexpected:{raw}"


def _run_concurrent_create(
    db_path: Path,
    raw_cmd: bytes,
    *,
    scope: CreateV020Scope,
    headers: list[str],
    base_rev_id: str,
) -> list[dict[str, Any]]:
    barrier = threading.Barrier(2)
    results: list[dict[str, Any]] = []
    lock = threading.Lock()

    def _worker(rev_id: str) -> None:
        barrier.wait()
        res = receive_expense_create_v020(
            db_path,
            raw_cmd,
            scope=scope,
            version_headers=headers,
            result_revision_id=rev_id,
        )
        with lock:
            results.append(res)

    t1 = threading.Thread(target=_worker, args=(base_rev_id,))
    t2 = threading.Thread(target=_worker, args=(base_rev_id + "-b",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    return results


def _run_lookup_under_write_lock(
    db_path: Path,
    *,
    write_cmd: bytes,
    lookup_query: bytes,
    scope: CreateV020Scope,
    write_headers: list[str],
    result_revision_id: str,
    tx_resolution: str,
) -> dict[str, Any]:
    """Hold a real BEGIN IMMEDIATE write transaction open, query receipts, then commit/rollback."""
    locked = threading.Event()
    release = threading.Event()
    writer_outcome: dict[str, Any] = {}

    def _hook() -> None:
        locked.set()
        if not release.wait(timeout=15.0):
            raise TimeoutError("write lock release timed out")
        if tx_resolution == "rollback":
            raise RuntimeError("simulated_rollback_before_commit")

    def _writer() -> None:
        try:
            writer_outcome["res"] = receive_expense_create_v020(
                db_path,
                write_cmd,
                scope=scope,
                version_headers=write_headers,
                result_revision_id=result_revision_id,
                before_commit_hook=_hook,
            )
        except RuntimeError as exc:
            writer_outcome["rolled_back"] = str(exc)
        except Exception as exc:  # pragma: no cover - surfaced by caller assertion
            writer_outcome["unexpected_error"] = repr(exc)

    thread = threading.Thread(target=_writer)
    thread.start()
    if not locked.wait(timeout=15.0):
        release.set()
        thread.join(timeout=5.0)
        raise AssertionError("Writer failed to acquire BEGIN IMMEDIATE write lock")

    try:
        during_omitted = lookup_create_receipt_v020(
            db_path, lookup_query, scope=scope, version_headers=[]
        )
        during_v010 = lookup_create_receipt_v020(
            db_path, lookup_query, scope=scope, version_headers=[LEGACY_CONTRACT_VERSION]
        )
        during_v020 = lookup_create_receipt_v020(
            db_path, lookup_query, scope=scope, version_headers=[CONTRACT_VERSION]
        )
    finally:
        release.set()
        thread.join(timeout=15.0)

    if "unexpected_error" in writer_outcome:
        raise AssertionError(f"Unexpected writer failure: {writer_outcome['unexpected_error']}")

    after_v010 = lookup_create_receipt_v020(
        db_path, lookup_query, scope=scope, version_headers=[LEGACY_CONTRACT_VERSION]
    )
    after_v020 = lookup_create_receipt_v020(
        db_path, lookup_query, scope=scope, version_headers=[CONTRACT_VERSION]
    )
    return {
        "during_omitted": during_omitted,
        "during_v010": during_v010,
        "during_v020": during_v020,
        "after_v010": after_v010,
        "after_v020": after_v020,
        "writer_outcome": writer_outcome,
    }


def _encode_step_input(step: dict[str, Any]) -> bytes:
    raw = json.dumps(step["input"], ensure_ascii=False).encode("utf-8")
    pad = int(step.get("padding_spaces", 0))
    if pad > 0:
        return (b" " * pad) + raw + (b"\n" * min(pad, 16))
    return raw


def verify_bundle(bundle_dir: Path = DEFAULT_BUNDLE_DIR) -> dict[str, Any]:
    """Verify manifest digests, canonical digests, and execute all normative vectors."""
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest["contract_id"] != CONTRACT_ID or manifest["contract_version"] != CONTRACT_VERSION:
        raise AssertionError("Manifest contract identity mismatch")
    if manifest["status"] != "candidate" or manifest["shared_contract_version"] is not None:
        raise AssertionError("Manifest candidate status mismatch")
    if set(manifest["files"].keys()) != REQUIRED_BUNDLE_FILES:
        raise AssertionError("Manifest file list mismatch")

    for name, expected_sha in manifest["files"].items():
        actual_sha = hashlib.sha256((bundle_dir / name).read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise AssertionError(f"Digest mismatch for {name}")

    digests = json.loads((bundle_dir / "canonical-digests.json").read_text(encoding="utf-8"))
    computed: dict[str, str] = {}
    for case in digests["cases"]:
        _, c_bytes, c_sha = canonicalize_create_intent(
            case["raw_json"].encode("utf-8"), case["channel"]
        )
        if c_bytes.decode("utf-8") != case["canonical_json"]:
            raise AssertionError(f"Canonical JSON mismatch for {case['id']}")
        if c_bytes.hex() != case["canonical_utf8_hex"]:
            raise AssertionError(f"Canonical hex mismatch for {case['id']}")
        if c_sha != case["sha256"]:
            raise AssertionError(f"Canonical SHA-256 mismatch for {case['id']}")
        computed[case["id"]] = c_sha
    for rel in digests["relations"]:
        vals = [computed[cid] for cid in rel["ids"]]
        if rel["relation"] == "same" and len(set(vals)) != 1:
            raise AssertionError(f"Expected identical digest: {rel['ids']}")
        if rel["relation"] == "different" and len(set(vals)) != len(vals):
            raise AssertionError(f"Expected distinct digests: {rel['ids']}")

    normative = json.loads((bundle_dir / "normative-vectors.json").read_text(encoding="utf-8"))
    defaults = normative["defaults"]
    passed_steps = 0

    with tempfile.TemporaryDirectory(prefix="tf-v020-cand-") as td:
        for sc in normative["scenarios"]:
            db_path = Path(td) / f"{sc['id']}.sqlite"
            init_expenses = list(sc.get("initial_expenses", defaults["initial_expenses"]))
            if sc.get("fill_expenses_to"):
                target_n = int(sc["fill_expenses_to"])
                while len(init_expenses) < target_n:
                    idx = len(init_expenses) + 1
                    init_expenses.append(
                        {
                            "id": f"exp-fill-{idx:04d}",
                            "title": f"填充消费{idx}",
                            "amount_cents": 100,
                            "currency": "CNY",
                            "category": "other",
                            "notes": "",
                        }
                    )
            init_reference_source_db(
                db_path,
                dataset_id=defaults["dataset_id"],
                travel_id=defaults["travel_id"],
                branch_id=defaults["branch_id"],
                initial_revision_id=defaults["initial_revision_id"],
                initial_itinerary=dict(defaults["initial_itinerary"]),
                initial_expenses=init_expenses,
                extra_branches=sc.get("extra_branches"),
                archived=bool(sc.get("archived", False)),
            )
            scope = CreateV020Scope(
                dataset_id=defaults["dataset_id"],
                authorized_devices=frozenset(defaults["authorized_devices"]),
                authorized_targets=frozenset([(defaults["travel_id"], defaults["branch_id"])]),
            )
            for step in sc["steps"]:
                action = step["action"]
                if action == "desktop_revision":
                    append_desktop_revision(
                        db_path,
                        dataset_id=defaults["dataset_id"],
                        travel_id=step.get("travel_id", defaults["travel_id"]),
                        branch_id=step.get("branch_id", defaults["branch_id"]),
                        new_revision_id=step["new_revision_id"],
                        trigger=step["trigger"],
                        itinerary_patch=step.get("itinerary_patch"),
                        add_expenses=step.get("add_expenses"),
                        delete_entity_ids=step.get("delete_entity_ids"),
                        parent_override=step.get("parent_override"),
                        advance_head=bool(step.get("advance_head", True)),
                    )
                    passed_steps += 1
                    continue

                if action == "set_parent_revision":
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute(
                            "UPDATE revisions SET parent_revision_id = ? "
                            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ? "
                            "AND revision_id = ?",
                            (
                                step["parent_revision_id"],
                                defaults["dataset_id"],
                                step.get("travel_id", defaults["travel_id"]),
                                step.get("branch_id", defaults["branch_id"]),
                                step["revision_id"],
                            ),
                        )
                        conn.commit()
                    passed_steps += 1
                    continue

                if action == "lookup_under_write_lock":
                    lock_res = _run_lookup_under_write_lock(
                        db_path,
                        write_cmd=json.dumps(step["write_input"], ensure_ascii=False).encode(
                            "utf-8"
                        ),
                        lookup_query=json.dumps(step["lookup_input"], ensure_ascii=False).encode(
                            "utf-8"
                        ),
                        scope=scope,
                        write_headers=step.get("version_headers", [CONTRACT_VERSION]),
                        result_revision_id=step["result_revision_id"],
                        tx_resolution=step["tx_resolution"],
                    )
                    exp = step["expected"]
                    for label in ("during_omitted", "during_v010", "during_v020"):
                        obs = _classify_outcome(lock_res[label], action)
                        if obs != exp["business_outcome"]:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']} ({label}): "
                                f"expected {exp['business_outcome']}, got {obs} ({lock_res[label]})"
                            )
                    after_exp = exp["after_outcome"]
                    for label in ("after_v010", "after_v020"):
                        obs = _classify_outcome(lock_res[label], action)
                        if obs != after_exp:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']} ({label}): "
                                f"expected {after_exp}, got {obs} ({lock_res[label]})"
                            )
                    if "after_receipt_checks" in exp:
                        rcpt = lock_res["after_v020"].get("receipt") or {}
                        for k, v in exp["after_receipt_checks"].items():
                            if rcpt.get(k) != v:
                                raise AssertionError(
                                    f"{sc['id']}/{step['name']}: "
                                    f"after receipt[{k}]={rcpt.get(k)} != {v}"
                                )
                        v1_rcpt = lock_res["after_v010"].get("receipt") or {}
                        if "merge_mode" in v1_rcpt or "base_revision_id" in v1_rcpt:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: 0.1.0 receipt leaked v0.2.0 fields"
                            )
                elif action == "concurrent_create":
                    raw_cmd = json.dumps(step["input"], ensure_ascii=False).encode("utf-8")
                    headers = step.get("version_headers", [CONTRACT_VERSION])
                    results = _run_concurrent_create(
                        db_path,
                        raw_cmd,
                        scope=scope,
                        headers=headers,
                        base_rev_id=step["result_revision_id"],
                    )
                    if len(results) != 2:
                        raise AssertionError(f"{sc['id']}/{step['name']}: expected 2 results")
                    replayed_flags = sorted(bool(r.get("replayed")) for r in results)
                    if replayed_flags != [False, True]:
                        raise AssertionError(
                            f"{sc['id']}/{step['name']}: expected [False, True], got {results}"
                        )
                    rids = {r["receipt"]["result_revision_id"] for r in results}
                    if len(rids) != 1:
                        raise AssertionError(f"{sc['id']}/{step['name']}: mismatched receipts")
                    if results[0]["receipt"] != results[1]["receipt"]:
                        raise AssertionError(
                            f"{sc['id']}/{step['name']}: concurrent receipts diverged"
                        )
                    exp = step["expected"]
                    primary = next(r for r in results if not r.get("replayed"))
                    replayed = next(r for r in results if r.get("replayed"))
                    if "business_outcome" in exp:
                        actual_primary = _classify_outcome(primary, "create")
                        if actual_primary != exp["business_outcome"]:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: expected {exp['business_outcome']}, "
                                f"got {actual_primary}"
                            )
                        if _classify_outcome(replayed, "create") != "replayed_committed":
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: expected replayed_committed"
                            )
                    if "receipt_checks" in exp:
                        rcpt = primary["receipt"]
                        for k, v in exp["receipt_checks"].items():
                            if rcpt.get(k) != v:
                                raise AssertionError(
                                    f"{sc['id']}/{step['name']}: receipt[{k}]={rcpt.get(k)} != {v}"
                                )
                else:
                    raw_bytes = _encode_step_input(step)
                    headers = step.get("version_headers", [CONTRACT_VERSION])
                    if action == "create_drop_reply":
                        try:
                            receive_expense_create_v020(
                                db_path,
                                raw_bytes,
                                scope=scope,
                                version_headers=headers,
                                result_revision_id=step.get("result_revision_id"),
                                drop_reply_after_commit=True,
                            )
                            raise AssertionError("Expected simulated dropped reply")
                        except ConnectionResetError:
                            res = {"ok": True, "state": "dropped_after_commit"}
                    elif action == "create":
                        res = receive_expense_create_v020(
                            db_path,
                            raw_bytes,
                            scope=scope,
                            version_headers=headers,
                            result_revision_id=step.get("result_revision_id"),
                        )
                    elif action == "lookup":
                        res = lookup_create_receipt_v020(
                            db_path,
                            raw_bytes,
                            scope=scope,
                            version_headers=headers,
                        )
                    else:
                        raise AssertionError(f"Unknown action: {action}")

                    exp = step["expected"]
                    if action != "create_drop_reply":
                        actual_outcome = _classify_outcome(res, action)
                        if actual_outcome != exp["business_outcome"]:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: expected {exp['business_outcome']}, "
                                f"got {actual_outcome} ({res})"
                            )
                        if "error_code" in exp and res.get("error") != exp["error_code"]:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: "
                                f"error={res.get('error')} != {exp['error_code']}"
                            )
                        if "receipt_checks" in exp:
                            rcpt = res.get("receipt") or {}
                            for k, v in exp["receipt_checks"].items():
                                if rcpt.get(k) != v:
                                    actual_val = rcpt.get(k)
                                    raise AssertionError(
                                        f"{sc['id']}/{step['name']}: "
                                        f"receipt[{k}]={actual_val} != {v}"
                                    )

                if "db_checks" in step["expected"]:
                    checks = step["expected"]["db_checks"]
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.row_factory = sqlite3.Row
                        br_row = conn.execute(
                            "SELECT head_revision_id FROM branches "
                            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                            (defaults["dataset_id"], defaults["travel_id"], defaults["branch_id"]),
                        ).fetchone()
                        rev_row = conn.execute(
                            "SELECT itinerary_json, expenses_json FROM revisions "
                            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ? "
                            "AND revision_id = ?",
                            (
                                defaults["dataset_id"],
                                defaults["travel_id"],
                                defaults["branch_id"],
                                str(br_row["head_revision_id"]),
                            ),
                        ).fetchone()
                        exps = json.loads(rev_row["expenses_json"])
                        itin = json.loads(rev_row["itinerary_json"])
                        rcpt_cnt = conn.execute(
                            "SELECT COUNT(*) FROM exchange_receipts WHERE branch_id = ?",
                            (defaults["branch_id"],),
                        ).fetchone()[0]
                        rev_cnt = conn.execute(
                            "SELECT COUNT(*) FROM revisions "
                            "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                            (defaults["dataset_id"], defaults["travel_id"], defaults["branch_id"]),
                        ).fetchone()[0]
                    if "head_revision_id" in checks and (
                        str(br_row["head_revision_id"]) != checks["head_revision_id"]
                    ):
                        raise AssertionError(f"{sc['id']}/{step['name']}: head mismatch")
                    if "revision_count" in checks and rev_cnt != checks["revision_count"]:
                        raise AssertionError(
                            f"{sc['id']}/{step['name']}: revision_count={rev_cnt} != "
                            f"{checks['revision_count']}"
                        )
                    if "expense_count" in checks and len(exps) != checks["expense_count"]:
                        raise AssertionError(
                            f"{sc['id']}/{step['name']}: expense_count={len(exps)} != "
                            f"{checks['expense_count']}"
                        )
                    if "paid_cents" in checks:
                        total = sum(int(e["amount_cents"]) for e in exps)
                        if total != checks["paid_cents"]:
                            raise AssertionError(
                                f"{sc['id']}/{step['name']}: paid_cents={total} != "
                                f"{checks['paid_cents']}"
                            )
                    if "receipt_count" in checks and rcpt_cnt != checks["receipt_count"]:
                        raise AssertionError(
                            f"{sc['id']}/{step['name']}: receipt_count={rcpt_cnt} != "
                            f"{checks['receipt_count']}"
                        )
                    if "day1_title" in checks and itin.get("day1_title") != checks["day1_title"]:
                        raise AssertionError(f"{sc['id']}/{step['name']}: day1_title mismatch")
                passed_steps += 1

    return {
        "ok": True,
        "contract_id": CONTRACT_ID,
        "contract_version": CONTRACT_VERSION,
        "scenarios": len(normative["scenarios"]),
        "steps": passed_steps,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify travelflow.expense-create-candidate 0.2.0-candidate.1 bundle."
    )
    parser.add_argument("--contract-bundle", type=Path, default=DEFAULT_BUNDLE_DIR)
    args = parser.parse_args(argv)
    result = verify_bundle(args.contract_bundle)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
