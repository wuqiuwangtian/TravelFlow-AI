"""Desktop receive path for frozen travelflow.expense-create 0.1.0 into real trip ledgers.

Transaction & checkpoint recovery design:
- Existing routes_itinerary._save_revision commits LangGraph checkpoints, versions, plans,
  and sessions across separate SQLite transactions/connections, and SessionStore shares a
  single aiosqlite.Connection across coroutines.
- To prevent cross-coroutine half-commits or unintended rollbacks on the shared SessionStore
  connection, receive_expense_create and lookup_exchange_receipt open a dedicated SQLite
  connection (isolation_level=None) and execute versions + plans + sessions.updated_at +
  exchange_operation_receipts inside one exclusive BEGIN IMMEDIATE ... COMMIT transaction.
- Newly received versions are committed with checkpoint_id=NULL. After commit (and on any
  idempotent replay, chat turn, itinerary edit, fork, undo, or studio adoption), the durable
  idempotent helper recover_exchange_checkpoint() reconciles LangGraph's checkpoint to the
  committed head version and stamps versions.checkpoint_id.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import aiosqlite

from app.agents.checkpoint import thread_config
from app.domain.enums import PlanStatus
from app.domain.itinerary import ExpenseInput, Itinerary
from app.domain.models import Requirements
from app.services.branch_lock import branch_guard
from app.services.itinerary_service import sync_markdown
from app.services.travel_service import add_expense_with_id
from app.storage.session_store import SessionStore

CONTRACT_ID = "travelflow.expense-create"
CONTRACT_VERSION = "0.1.0"
CONTRACT_CANDIDATE_ID = "travelflow.expense-create-candidate"
CONTRACT_VERSION_V020_CANDIDATE = "0.2.0-candidate.2"
EXPENSE_CREATE_VERSION_HEADER = "X-Exchange-Expense-Create-Version"
CANONICAL_PROFILE = "p1-host-intent-c14n-1"
CONTROL_PROFILE = "p1-host-control-1"
QUERY_PROFILE = "p1-host-query-1"
SAFE_INTEGER = 2**53 - 1
MAX_CANONICAL_BYTES = 65536
MAX_RAW_BODY_BYTES = 131072
MAX_BRANCH_EXPENSES = 2000


def resolve_expense_create_version(
    header_values: list[str] | None = None,
    *,
    allow_v020_candidate: bool = False,
) -> tuple[str | None, str | None]:
    """Negotiate expense.create / receipt.lookup contract version from HTTP header values.

    - Header omitted or single `"0.1.0"` -> frozen `"0.1.0"` (strict current-head equality).
    - Single `"0.2.0-candidate.2"` when opt-in enabled -> ancestor-append candidate.
    - Empty, duplicate, unknown, or disabled -> fail-closed `unsupported_contract_version`.
    """
    if not header_values:
        return CONTRACT_VERSION, None
    if len(header_values) != 1:
        return None, "unsupported_contract_version"
    raw = header_values[0]
    val = raw.strip() if isinstance(raw, str) else ""
    if val == CONTRACT_VERSION:
        return CONTRACT_VERSION, None
    if allow_v020_candidate and val == CONTRACT_VERSION_V020_CANDIDATE:
        return CONTRACT_VERSION_V020_CANDIDATE, None
    return None, "unsupported_contract_version"


OPERATION_KEYS = frozenset({"dataset_id", "source_device_id", "operation_id"})
TARGET_KEYS = frozenset({"travel_id", "branch_id", "entity_id"})
EXPENSE_CREATE_FIELDS = frozenset(
    {
        "title",
        "notes",
        "currency",
        "amount_cents",
        "paid_on",
        "category",
        "day",
        "activity_id",
        "receipt_ids",
        "allow_shared_receipts",
        "budget_item_id",
        "settles_budget",
    }
)
EXPENSE_CATEGORIES = frozenset({"transport", "lodging", "meal", "ticket", "shopping", "other"})
NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class ExchangeRejected(Exception):
    """Deterministic contract rejection with stable error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ExchangeReceiveScope:
    """Explicit receiver-verified identity, dataset, and target (travel_id, branch_id) scope."""

    dataset_id: str
    authorized_devices: frozenset[str]
    authorized_targets: frozenset[tuple[str, str]]
    can_write: bool = True
    can_lookup_receipt: bool = True
    can_read_expense_snapshot: bool = False
    can_read_itinerary_snapshot: bool = False


class _TokenReader:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def _whitespace(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def _take(self, expected: str) -> None:
        self._whitespace()
        if not self.text.startswith(expected, self.pos):
            raise ExchangeRejected("json")
        self.pos += len(expected)

    def _string(self) -> str:
        self._whitespace()
        if not self.text.startswith('"', self.pos):
            raise ExchangeRejected("json")
        try:
            scan = json.decoder.scanstring  # type: ignore[attr-defined]
            value, self.pos = scan(self.text, self.pos + 1, True)
            return str(value)
        except (ValueError, json.JSONDecodeError):
            raise ExchangeRejected("json") from None

    def _value(self) -> Any:
        self._whitespace()
        if self.pos == len(self.text):
            raise ExchangeRejected("json")
        char = self.text[self.pos]
        if char == '"':
            return ["string", self._string()]
        if char == "{":
            self.pos += 1
            pairs = []
            self._whitespace()
            if not self.text.startswith("}", self.pos):
                while True:
                    key = self._string()
                    self._take(":")
                    pairs.append([key, self._value()])
                    self._whitespace()
                    if self.text.startswith("}", self.pos):
                        break
                    self._take(",")
            self._take("}")
            return ["object", pairs]
        if char == "[":
            self.pos += 1
            items = []
            self._whitespace()
            if not self.text.startswith("]", self.pos):
                while True:
                    items.append(self._value())
                    self._whitespace()
                    if self.text.startswith("]", self.pos):
                        break
                    self._take(",")
            self._take("]")
            return ["array", items]
        for spelling, result in (
            ("true", ["boolean", True]),
            ("false", ["boolean", False]),
            ("null", ["null"]),
        ):
            if self.text.startswith(spelling, self.pos):
                self.pos += len(spelling)
                return result
        match = NUMBER_RE.match(self.text, self.pos)
        if match:
            self.pos = match.end()
            return ["number", match[0]]
        raise ExchangeRejected("json")

    def document(self) -> Any:
        tree = self._value()
        self._whitespace()
        if self.pos != len(self.text):
            raise ExchangeRejected("json")
        return tree


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ExchangeRejected(code)


def _check_scalar(value: str) -> None:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ExchangeRejected("unicode")


def _check_tree(node: Any) -> None:
    tag = node[0]
    if tag == "string":
        _check_scalar(node[1])
    elif tag == "array":
        for item in node[1]:
            _check_tree(item)
    elif tag == "object":
        seen: set[str] = set()
        for key, value in node[1]:
            _check_scalar(key)
            if key in seen:
                raise ExchangeRejected("duplicate_key")
            seen.add(key)
            _check_tree(value)


def _parse_exact_integer(token: str) -> int:
    _require(len(token) <= 64, "resource_number")
    mantissa, _, exponent = token.lower().partition("e")
    whole, _, fraction = mantissa.lstrip("-").partition(".")
    coefficient = int(whole + fraction)
    if coefficient == 0:
        return 0
    power = int(exponent or "0") - len(fraction)
    _require(1 <= len(str(coefficient)) + power <= 16, "integer_range")
    if power < 0:
        coefficient, remainder = divmod(coefficient, 10**-power)
        _require(remainder == 0, "integer_range")
    else:
        coefficient *= 10**power
    _require(coefficient <= SAFE_INTEGER, "integer_range")
    return -coefficient if mantissa.startswith("-") else coefficient


def _read_canonical_value(node: Any) -> Any:
    tag = node[0]
    if tag == "object":
        pairs = sorted(node[1], key=lambda pair: pair[0].encode("utf-16-be"))
        return {key: _read_canonical_value(value) for key, value in pairs}
    if tag == "array":
        return [_read_canonical_value(value) for value in node[1]]
    if tag == "number":
        return _parse_exact_integer(node[1])
    return None if tag == "null" else node[1]


def _check_shape(value: Any, required: frozenset[str]) -> None:
    _require(isinstance(value, dict) and value.keys() == required, "shape")


def _check_identifiers(value: Any, keys: frozenset[str]) -> None:
    _check_shape(value, keys)
    for item in value.values():
        _require(
            isinstance(item, str) and 1 <= len(item) <= 256 and len(item.encode()) <= 1024,
            "identity",
        )


def canonicalize_exchange_intent(raw: bytes, channel: str) -> tuple[dict[str, Any], bytes, str]:
    """Decode and canonicalize a 0.1.0 control or receipt-query envelope."""
    _require(channel in ("control", "receipt-query"), "canonical_channel")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ExchangeRejected("encoding") from None
    tree = _TokenReader(text).document()
    _check_tree(tree)
    value = _read_canonical_value(tree)

    is_query = channel == "receipt-query"
    base_keys = frozenset({"profile", "kind", "operation"})
    expected_keys = (
        base_keys
        if is_query
        else base_keys | frozenset({"target", "expected_revision_id", "payload"})
    )
    _check_shape(value, expected_keys)
    _check_identifiers(value["operation"], OPERATION_KEYS)
    _require(
        value["profile"] == (QUERY_PROFILE if is_query else CONTROL_PROFILE),
        "unsupported_profile",
    )
    if is_query:
        _require(value["kind"] == "receipt.lookup", "unsupported_command")
    else:
        _require(value["kind"] == "expense.create", "unsupported_command")
        _check_identifiers(value["target"], TARGET_KEYS)
        _check_identifiers({"revision": value["expected_revision_id"]}, frozenset({"revision"}))
        payload = value["payload"]
        _check_shape(payload, EXPENSE_CREATE_FIELDS)
        _require(type(payload["amount_cents"]) is int, "type")
        _require(1 <= payload["amount_cents"] <= 9_999_999_999, "integer_range")
        if payload["day"] is not None:
            _require(type(payload["day"]) is int, "type")
            _require(1 <= payload["day"] <= 60, "integer_range")

    document = {
        "canonical_profile": CANONICAL_PROFILE,
        "channel": channel,
        "intent": value,
    }
    encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _require(len(encoded) <= MAX_CANONICAL_BYTES, "canonical_bytes")
    return value, encoded, hashlib.sha256(encoded).hexdigest()


def _validate_v010_capabilities(payload: dict[str, Any]) -> None:
    title = payload["title"]
    _require(isinstance(title, str), "type")
    _require(1 <= len(title) <= 100 and title.strip() != "", "invalid_field")
    _require(not any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in title), "invalid_field")

    notes = payload["notes"]
    _require(isinstance(notes, str) and len(notes) <= 1000, "invalid_field")
    _require(
        not any(
            (ord(ch) < 0x20 and ch not in ("\t", "\n", "\r")) or 0x7F <= ord(ch) <= 0x9F
            for ch in notes
        ),
        "invalid_field",
    )

    _require(isinstance(payload["currency"], str), "type")
    _require(payload["currency"] == "CNY", "unsupported_capability")
    _require(payload["paid_on"] is None, "unsupported_capability")
    _require(isinstance(payload["category"], str), "type")
    _require(payload["category"] in EXPENSE_CATEGORIES, "invalid_field")
    _require(payload["day"] is None, "unsupported_capability")
    _require(payload["activity_id"] is None, "unsupported_capability")
    _require(isinstance(payload["receipt_ids"], list), "type")
    _require(len(payload["receipt_ids"]) == 0, "unsupported_capability")
    _require(type(payload["allow_shared_receipts"]) is bool, "type")
    _require(payload["budget_item_id"] is None, "unsupported_capability")
    _require(type(payload["settles_budget"]) is bool, "type")
    _require(not payload["settles_budget"], "invalid_field")


def _authorize_scope(
    scope: ExchangeReceiveScope,
    operation: dict[str, Any],
    *,
    require_write: bool,
    target: dict[str, Any] | None = None,
) -> None:
    if require_write and not scope.can_write:
        raise ExchangeRejected("unauthorized")
    if not require_write and not scope.can_lookup_receipt:
        raise ExchangeRejected("unauthorized")
    if operation["dataset_id"] != scope.dataset_id:
        raise ExchangeRejected("unauthorized")
    if operation["source_device_id"] not in scope.authorized_devices:
        raise ExchangeRejected("unauthorized")
    if target is not None and (target["travel_id"], target["branch_id"]) not in (
        scope.authorized_targets
    ):
        raise ExchangeRejected("unauthorized")


def _format_receipt(row: Any, *, contract_version: str = CONTRACT_VERSION) -> dict[str, Any]:
    base: dict[str, Any] = {
        "operation": {
            "dataset_id": row["dataset_id"],
            "source_device_id": row["source_device_id"],
            "operation_id": row["operation_id"],
        },
        "kind": row["kind"],
        "canonical_profile": row["canonical_profile"],
        "intent_sha256": row["intent_sha256"],
        "effect": row["effect"],
        "result_revision_id": row["result_version_id"],
        "travel_id": row["session_id"],
        "branch_id": row["branch_id"],
        "entity_id": row["entity_id"],
        "origin_direction": row["origin_direction"],
    }
    if contract_version == CONTRACT_VERSION_V020_CANDIDATE:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        merge_mode = row["merge_mode"] if "merge_mode" in keys else None
        base_rev = row["base_revision_id"] if "base_revision_id" in keys else None
        applied_rev = (
            row["applied_onto_revision_id"] if "applied_onto_revision_id" in keys else None
        )
        if merge_mode is not None and base_rev is not None and applied_rev is not None:
            base["receipt_format"] = "v0.2.0"
            base["merge_mode"] = str(merge_mode)
            base["base_revision_id"] = str(base_rev)
            base["applied_onto_revision_id"] = str(applied_rev)
        else:
            # Historical 0.1.0 receipt: NEVER fabricate or guess merge_mode/base/applied_onto.
            base["receipt_format"] = "legacy_0.1.0"
            base["merge_mode"] = None
            base["base_revision_id"] = None
            base["applied_onto_revision_id"] = None
    return base


def _extract_plan_expense_ids(raw_itinerary: Any) -> set[str] | None:
    """Return set of expense IDs from plans.itinerary JSON, or None if missing/malformed."""
    if not isinstance(raw_itinerary, str) or not raw_itinerary:
        return None
    try:
        parsed = json.loads(raw_itinerary)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    expenses = parsed.get("expenses")
    if expenses is None:
        return set()
    if not isinstance(expenses, list):
        return None
    ids: set[str] = set()
    for item in expenses:
        if not isinstance(item, dict):
            return None
        eid = item.get("id")
        if not isinstance(eid, str) or not eid:
            return None
        ids.add(eid)
    return ids


async def _prove_branch_ancestor_lineage(
    tx_conn: aiosqlite.Connection,
    *,
    branch_id: str,
    head_version_id: str,
    expected_revision_id: str,
) -> tuple[list[aiosqlite.Row], int, dict[str, int]] | None:
    """Prove same-branch unbroken acyclic lineage from seq=1..head containing expected_revision_id.

    Rules for real TravelFlow databases (including pre-upgrade legacy DBs):
    1. Every version on branch_id must form a strictly contiguous, duplicate-free sequence 1..N
       ending at head_version_id.
    2. seq=1 must have parent_version_id IS NULL.
    3. For seq > 1:
       - If parent_version_id IS NOT NULL, it must equal the exact id of seq - 1 on this branch.
       - If parent_version_id IS NULL, it is allowed ONLY inside the pre-upgrade legacy prefix
         before any non-null parent_version_id appears on this branch.
    4. expected_revision_id must appear on this exact branch's lineage.
    5. Every version from expected_revision_id through head_version_id (inclusive) must have a
       plans row with parseable itinerary JSON so intervening entity history can be proved.
    """
    cur = await tx_conn.execute(
        "SELECT v.id, v.seq, v.parent_version_id, p.version_id AS plan_version_id, p.itinerary "
        "FROM versions v "
        "LEFT JOIN plans p ON p.version_id = v.id "
        "WHERE v.branch_id = ? "
        "ORDER BY v.seq ASC",
        (branch_id,),
    )
    rows = list(await cur.fetchall())
    if not rows or str(rows[-1]["id"]) != head_version_id:
        return None

    id_to_seq: dict[str, int] = {}
    base_idx: int | None = None
    saw_explicit_parent = False
    for idx, row in enumerate(rows):
        expected_seq = idx + 1
        if int(row["seq"]) != expected_seq:
            return None
        vid = str(row["id"])
        if vid in id_to_seq:
            return None
        parent_id = row["parent_version_id"]
        if expected_seq == 1:
            if parent_id is not None:
                return None
        elif parent_id is not None:
            saw_explicit_parent = True
            if str(parent_id) != str(rows[idx - 1]["id"]):
                return None
        elif saw_explicit_parent:
            return None
        id_to_seq[vid] = expected_seq
        if vid == expected_revision_id:
            base_idx = idx

    if base_idx is None:
        return None

    for row in rows[base_idx:]:
        if row["plan_version_id"] is None:
            return None
        if _extract_plan_expense_ids(row["itinerary"]) is None:
            return None

    return rows, base_idx, id_to_seq


async def _find_blocking_outbound_patches(
    tx_conn: aiosqlite.Connection,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    source_device_id: str,
    expected_revision_id: str,
    current_head_id: str,
    id_to_seq: dict[str, int],
) -> list[str] | None:
    """Verify any unconfirmed outbound patches for this device preserve strict delivery order.

    Returns None when committing the create is safe:
    - Either there are no unconfirmed outbound patches for this device on this branch, OR
    - Starting from the earlier of expected_revision_id and the first unconfirmed patch's
      expected_revision_id, every revision step all the way to current_head_id is accounted for
      strictly by either (a) an unconfirmed owned expense.patch (expected -> source) or (b) a
      previously committed v0.2.0 expense.create from this exact same device (applied_onto ->
      result), with every unconfirmed owned patch consumed in exact order.

    This allows consecutive offline creates from the same mobile device while a desktop patch
    is pending (e.g. P1: R0->R1, E2: R1->R2, E3: R2->R3), so mobile confirms E2 & E3 while
    keeping synced_desktop_revision_id at R0, applies & confirms P1(R0->R1), and walks its own
    committed bridges R1->R2->R3. Whenever a non-patch desktop edit or ambiguous patch breaks
    that contiguous chain, returns blocking outbound operation IDs so the receiver defers merge
    with zero writes and preserves both sides' pending queues.
    """
    from app.services.exchange_outbox import (
        _OUTBOUND_SELECT,
        resolve_outbound_patch_owner,
    )

    cur = await tx_conn.execute(
        _OUTBOUND_SELECT
        + " WHERE kind = 'expense.patch' "
        + "  AND delivery_state != 'confirmed' "
        + "  AND dataset_id = ? "
        + "  AND session_id = ? "
        + "  AND branch_id = ? "
        + "ORDER BY created_at ASC, operation_id ASC",
        (dataset_id, travel_id, branch_id),
    )
    pending_rows = list(await cur.fetchall())
    if not pending_rows:
        return None

    base_seq = id_to_seq[expected_revision_id]
    head_seq = id_to_seq[current_head_id]
    owned: list[tuple[int, int, Any]] = []
    ambiguous_ids: list[str] = []

    for row in pending_rows:
        owner = await resolve_outbound_patch_owner(tx_conn, row)
        src_rev = str(row["source_revision_id"])
        exp_rev = str(row["expected_revision_id"])
        src_seq = id_to_seq.get(src_rev)
        exp_seq = id_to_seq.get(exp_rev)
        if owner is None:
            if src_seq is None or base_seq < src_seq <= head_seq:
                ambiguous_ids.append(str(row["operation_id"]))
            continue
        if owner["source_device_id"] != source_device_id:
            continue
        if exp_seq is None or src_seq is None:
            ambiguous_ids.append(str(row["operation_id"]))
            continue
        owned.append((src_seq, exp_seq, row))

    if ambiguous_ids:
        return ambiguous_ids
    if not owned:
        return None

    owned.sort(key=lambda item: (item[0], item[1], str(item[2]["operation_id"])))
    if any(src_seq > head_seq for src_seq, _, _ in owned):
        return [str(r["operation_id"]) for _, _, r in owned]

    # Collect this exact device's own committed v0.2.0 create bridges (applied_onto -> result).
    cur = await tx_conn.execute(
        "SELECT applied_onto_revision_id, result_version_id "
        "FROM exchange_operation_receipts "
        "WHERE dataset_id = ? AND source_device_id = ? "
        "  AND session_id = ? AND branch_id = ? "
        "  AND kind = 'expense.create' AND origin_direction = 'received' "
        "  AND merge_mode IS NOT NULL AND applied_onto_revision_id IS NOT NULL",
        (dataset_id, source_device_id, travel_id, branch_id),
    )
    own_bridges: dict[str, str] = {}
    for b_row in await cur.fetchall():
        a_rev = str(b_row["applied_onto_revision_id"])
        r_rev = str(b_row["result_version_id"])
        if a_rev in id_to_seq and r_rev in id_to_seq and id_to_seq[r_rev] == id_to_seq[a_rev] + 1:
            own_bridges[a_rev] = r_rev

    earliest_patch_exp_seq = owned[0][1]
    earliest_patch_exp_rev = str(owned[0][2]["expected_revision_id"])
    cursor_rev = (
        expected_revision_id if base_seq <= earliest_patch_exp_seq else earliest_patch_exp_rev
    )

    patch_idx = 0
    visited: set[str] = set()
    while cursor_rev != current_head_id:
        if cursor_rev in visited:
            return [str(r["operation_id"]) for _, _, r in owned]
        visited.add(cursor_rev)
        if (
            patch_idx < len(owned)
            and str(owned[patch_idx][2]["expected_revision_id"]) == cursor_rev
        ):
            cursor_rev = str(owned[patch_idx][2]["source_revision_id"])
            patch_idx += 1
        elif cursor_rev in own_bridges:
            cursor_rev = own_bridges[cursor_rev]
        else:
            return [str(r["operation_id"]) for _, _, r in owned]

    if patch_idx != len(owned):
        return [str(r["operation_id"]) for _, _, r in owned]
    return None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _resolve_store_db_path(store: SessionStore) -> Path | None:
    cur = await store._conn.execute("PRAGMA database_list")
    rows = await cur.fetchall()
    for row in rows:
        if row["name"] == "main" and row["file"]:
            return Path(str(row["file"]))
    return None


async def _open_exclusive_connection(
    db_path: Path, *, busy_timeout_ms: int = 200
) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(str(db_path), isolation_level=None, timeout=10.0)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
    return conn


def _unique_plan_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate plan field: {key}")
        result[key] = value
    return result


def _has_unpreserved_keys(raw: Any, dumped: Any) -> bool:
    """Return True if raw JSON contains any key (top-level or nested) absent after model dump."""
    if isinstance(raw, dict):
        if not isinstance(dumped, dict):
            return True
        if set(raw.keys()) - set(dumped.keys()):
            return True
        return any(_has_unpreserved_keys(value, dumped[key]) for key, value in raw.items())
    if isinstance(raw, list):
        if not isinstance(dumped, list) or len(raw) != len(dumped):
            return True
        return any(
            _has_unpreserved_keys(r_item, d_item)
            for r_item, d_item in zip(raw, dumped, strict=True)
        )
    return False


async def _begin_immediate(conn: Any) -> bool:
    try:
        await conn.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return False
        raise


async def recover_exchange_checkpoint(
    store: SessionStore, graph: Any, branch_id: str
) -> str | None:
    """Reconcile LangGraph checkpoint to the latest committed exchange_receive version.

    Durable & idempotent:
    - Committed exchange_receive versions start with checkpoint_id IS NULL.
    - If the branch head is an unsynced exchange_receive version, this reconciles the
      LangGraph thread state to match the committed plans row (reusing the current
      checkpoint when state already matches) and stamps versions.checkpoint_id on an
      exclusive transaction boundary.
    - Caller must hold branch_guard(branch_id).
    """
    if graph is None:
        return None

    cur = await store._conn.execute(
        "SELECT id, trigger, checkpoint_id FROM versions "
        "WHERE branch_id = ? ORDER BY seq DESC LIMIT 1",
        (branch_id,),
    )
    head_row = await cur.fetchone()
    if (
        head_row is None
        or head_row["trigger"] not in ("exchange_receive", "itinerary_edit")
        or head_row["checkpoint_id"] is not None
    ):
        return None

    version_id = str(head_row["id"])
    cur = await store._conn.execute(
        "SELECT markdown, todos, itinerary, requirements FROM plans WHERE version_id = ?",
        (version_id,),
    )
    plan_row = await cur.fetchone()
    if plan_row is None or not plan_row["itinerary"]:
        return None

    itinerary = Itinerary.model_validate_json(plan_row["itinerary"])
    requirements = (
        Requirements.model_validate_json(plan_row["requirements"])
        if plan_row["requirements"]
        else Requirements()
    )
    markdown = str(plan_row["markdown"] or "")
    todos = json.loads(plan_row["todos"] or "[]")

    config = thread_config(branch_id)
    snapshot = await graph.aget_state(config)
    values = dict(snapshot.values or {})
    current_ckpt = (snapshot.config.get("configurable") or {}).get("checkpoint_id")

    already_synced = (
        bool(current_ckpt)
        and values.get("itinerary") == itinerary
        and values.get("plan_markdown") == markdown
        and values.get("requirements") == requirements
        and list(values.get("todos") or []) == todos
    )
    new_checkpoint_id: str | None
    if already_synced:
        new_checkpoint_id = str(current_ckpt)
    else:
        patch = {
            "pending_journey": None,
            "pending_place": None,
            "pending_replan": None,
            "pending_linked": None,
            "pending_move": None,
            "plan_markdown": markdown,
            "itinerary": itinerary,
            "requirements": requirements,
            "todos": todos,
            "revision": int(values.get("revision", 0)) + 1,
            "status": values.get("status", PlanStatus.REVIEWING),
            "updated_at": datetime.now(),
        }
        updated = await graph.aupdate_state(config, patch, as_node="refiner")
        raw_ckpt = (updated.get("configurable") or {}).get("checkpoint_id")
        if not raw_ckpt:
            return None
        new_checkpoint_id = str(raw_ckpt)

    db_path = await _resolve_store_db_path(store)
    if db_path is not None:
        tx_conn = await _open_exclusive_connection(db_path, busy_timeout_ms=5000)
        try:
            await tx_conn.execute("BEGIN IMMEDIATE")
            try:
                await tx_conn.execute(
                    "UPDATE versions SET checkpoint_id = ? WHERE id = ? AND checkpoint_id IS NULL",
                    (new_checkpoint_id, version_id),
                )
                await tx_conn.execute("COMMIT")
            except BaseException:
                if tx_conn.in_transaction:
                    await tx_conn.execute("ROLLBACK")
                raise
        finally:
            await tx_conn.close()
    else:
        await store._conn.execute(
            "UPDATE versions SET checkpoint_id = ? WHERE id = ? AND checkpoint_id IS NULL",
            (new_checkpoint_id, version_id),
        )
        await store._conn.commit()
    return str(new_checkpoint_id)


async def lookup_exchange_receipt(
    store: SessionStore,
    raw_query: bytes,
    *,
    scope: ExchangeReceiveScope,
    version_headers: list[str] | None = None,
    allow_v020_candidate: bool = False,
) -> dict[str, Any]:
    """Authorize caller first, then query durable exchange receipt on an exclusive connection."""
    contract_version, ver_err = resolve_expense_create_version(
        version_headers, allow_v020_candidate=allow_v020_candidate
    )
    if ver_err is not None or contract_version is None:
        return {"ok": False, "error": ver_err or "unsupported_contract_version"}
    is_v020 = contract_version == CONTRACT_VERSION_V020_CANDIDATE
    ver_extra = {"contract_version": contract_version} if is_v020 else {}

    try:
        if not scope.can_lookup_receipt:
            raise ExchangeRejected("unauthorized")
        query, _, _ = canonicalize_exchange_intent(raw_query, "receipt-query")
        op = query["operation"]
        _authorize_scope(scope, op, require_write=False)
    except ExchangeRejected as error:
        return {"ok": False, "error": error.code, **ver_extra}

    db_path = await _resolve_store_db_path(store)
    if db_path is None:
        return {"ok": False, "error": "invalid_target_state", **ver_extra}

    tx_conn = await _open_exclusive_connection(db_path)
    try:
        if not await _begin_immediate(tx_conn):
            return {"ok": True, "state": "unknown", "reason": "storage_busy", **ver_extra}
        try:
            cursor = await tx_conn.execute(
                "SELECT dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, effect, result_version_id, session_id, branch_id, entity_id, "
                "origin_direction, merge_mode, base_revision_id, applied_onto_revision_id "
                "FROM exchange_operation_receipts "
                "WHERE dataset_id = ? AND source_device_id = ? AND operation_id = ?",
                (op["dataset_id"], op["source_device_id"], op["operation_id"]),
            )
            row = await cursor.fetchone()
        finally:
            if tx_conn.in_transaction:
                await tx_conn.execute("ROLLBACK")
    finally:
        await tx_conn.close()

    if row is None:
        return {
            "ok": True,
            "state": "not_found_at_settled_read",
            "receipt": None,
            **ver_extra,
        }
    if (row["session_id"], row["branch_id"]) not in scope.authorized_targets:
        return {"ok": False, "error": "unauthorized", **ver_extra}
    return {
        "ok": True,
        "state": "committed",
        "receipt": _format_receipt(row, contract_version=contract_version),
        **ver_extra,
    }


async def _commit_exchange_transaction(
    conn: aiosqlite.Connection, on_committed: Callable[[], None] | None
) -> None:
    """Observe the SQLite worker's commit result even if the HTTP operation is cancelled."""
    if on_committed is None:
        await conn.commit()
        return
    commit = asyncio.create_task(conn.commit())
    try:
        await asyncio.shield(commit)
    except asyncio.CancelledError:
        # The worker can already be executing COMMIT. Wait before reporting its outcome.
        await commit
        on_committed()
        raise
    on_committed()


async def receive_expense_create(
    store: SessionStore,
    raw_command: bytes,
    *,
    scope: ExchangeReceiveScope,
    graph: Any = None,
    version_headers: list[str] | None = None,
    allow_v020_candidate: bool = False,
    on_after_version_insert: Callable[[], Any] | Callable[[], Awaitable[Any]] | None = None,
    on_before_commit: Callable[[], Any] | Callable[[], Awaitable[Any]] | None = None,
    on_after_commit_before_reply: Callable[[str], Any]
    | Callable[[str], Awaitable[Any]]
    | None = None,
    on_tx_committed: Callable[[str], None] | None = None,
    on_tx_rolled_back: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Receive one 0.1.0 or 0.2.0-candidate.2 expense.create command atomically."""
    contract_version, ver_err = resolve_expense_create_version(
        version_headers, allow_v020_candidate=allow_v020_candidate
    )
    if ver_err is not None or contract_version is None:
        return {"ok": False, "error": ver_err or "unsupported_contract_version"}
    is_v020 = contract_version == CONTRACT_VERSION_V020_CANDIDATE
    ver_extra = {"contract_version": contract_version} if is_v020 else {}

    try:
        if not scope.can_write:
            raise ExchangeRejected("unauthorized")
        command, canonical_bytes, intent_sha256 = canonicalize_exchange_intent(
            raw_command, "control"
        )
        op = command["operation"]
        target = command["target"]
        _authorize_scope(scope, op, require_write=True, target=target)
    except ExchangeRejected as error:
        return {"ok": False, "error": error.code, **ver_extra}

    db_path = await _resolve_store_db_path(store)
    if db_path is None:
        return {"ok": False, "error": "invalid_target_state", **ver_extra}

    payload = command["payload"]
    canonical_text = canonical_bytes.decode("utf-8")

    async with branch_guard(target["branch_id"]):
        tx_conn = await _open_exclusive_connection(db_path)
        replayed_receipt: dict[str, Any] | None = None
        new_version_id: str | None = None
        committed_merge_mode: str | None = None
        committed_base_rev_id: str | None = None
        committed_applied_onto_rev_id: str | None = None
        try:
            if not await _begin_immediate(tx_conn):
                return {"ok": False, "error": "storage_busy", **ver_extra}
            try:
                # 1. Verify target (session_id, branch_id) exists and trip is not archived.
                cur = await tx_conn.execute(
                    "SELECT b.id, b.session_id, s.archived "
                    "FROM branches b JOIN sessions s ON s.id = b.session_id "
                    "WHERE b.id = ? AND b.session_id = ?",
                    (target["branch_id"], target["travel_id"]),
                )
                branch_row = await cur.fetchone()
                if branch_row is None or bool(branch_row["archived"]):
                    await tx_conn.execute("ROLLBACK")
                    return {"ok": False, "error": "unauthorized", **ver_extra}

                # 2. Check durable receipt by (dataset_id, source_device_id, operation_id).
                cur = await tx_conn.execute(
                    "SELECT dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                    "intent_sha256, canonical_intent_json, effect, result_version_id, session_id, "
                    "branch_id, entity_id, origin_direction, merge_mode, base_revision_id, "
                    "applied_onto_revision_id "
                    "FROM exchange_operation_receipts "
                    "WHERE dataset_id = ? AND source_device_id = ? AND operation_id = ?",
                    (op["dataset_id"], op["source_device_id"], op["operation_id"]),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    await tx_conn.execute("ROLLBACK")
                    if (
                        existing["intent_sha256"] == intent_sha256
                        and existing["canonical_intent_json"] == canonical_text
                    ):
                        replayed_receipt = _format_receipt(
                            existing, contract_version=contract_version
                        )
                    else:
                        return {"ok": False, "error": "intent_conflict", **ver_extra}

                if replayed_receipt is None:
                    # 3. Validate 0.1.0 unlinked CNY expense capabilities and field rules.
                    try:
                        _validate_v010_capabilities(payload)
                    except ExchangeRejected as error:
                        await tx_conn.execute("ROLLBACK")
                        return {"ok": False, "error": error.code, **ver_extra}

                    # 4. Read current branch head version + prove baseline/ancestor lineage.
                    cur = await tx_conn.execute(
                        "SELECT id, seq, detail_level FROM versions "
                        "WHERE branch_id = ? ORDER BY seq DESC LIMIT 1",
                        (target["branch_id"],),
                    )
                    head_row = await cur.fetchone()
                    if head_row is None:
                        await tx_conn.execute("ROLLBACK")
                        return {
                            "ok": False,
                            "error": ("unprovable_ancestor" if is_v020 else "baseline_conflict"),
                            "current_revision_id": None,
                            **ver_extra,
                        }

                    current_head_id = str(head_row["id"])
                    expected_rev_id = str(command["expected_revision_id"])
                    lineage_rows: list[aiosqlite.Row] = []
                    base_idx = 0

                    if not is_v020:
                        if current_head_id != expected_rev_id:
                            await tx_conn.execute("ROLLBACK")
                            return {
                                "ok": False,
                                "error": "baseline_conflict",
                                "current_revision_id": current_head_id,
                            }
                    else:
                        proved = await _prove_branch_ancestor_lineage(
                            tx_conn,
                            branch_id=target["branch_id"],
                            head_version_id=current_head_id,
                            expected_revision_id=expected_rev_id,
                        )
                        if proved is None:
                            await tx_conn.execute("ROLLBACK")
                            return {
                                "ok": False,
                                "error": "unprovable_ancestor",
                                "current_revision_id": current_head_id,
                                **ver_extra,
                            }
                        lineage_rows, base_idx, id_to_seq = proved
                        is_fast_forward = base_idx == len(lineage_rows) - 1
                        committed_merge_mode = (
                            "fast_forward" if is_fast_forward else "ancestor_append"
                        )
                        committed_base_rev_id = expected_rev_id
                        committed_applied_onto_rev_id = current_head_id

                        # Verify unconfirmed outbound patch order before mutating branch head
                        # (applies to both ancestor_append and chained fast_forward while a patch
                        # is still pending for this device).
                        blocking = await _find_blocking_outbound_patches(
                            tx_conn,
                            dataset_id=op["dataset_id"],
                            travel_id=target["travel_id"],
                            branch_id=target["branch_id"],
                            source_device_id=op["source_device_id"],
                            expected_revision_id=expected_rev_id,
                            current_head_id=current_head_id,
                            id_to_seq=id_to_seq,
                        )
                        if blocking:
                            await tx_conn.execute("ROLLBACK")
                            return {
                                "ok": False,
                                "error": "outbound_patch_order_conflict",
                                "current_revision_id": current_head_id,
                                "blocking_outbound_operation_ids": blocking,
                                **ver_extra,
                            }

                    cur = await tx_conn.execute(
                        "SELECT markdown, citations, todos, searched_at, itinerary, requirements "
                        "FROM plans WHERE version_id = ?",
                        (current_head_id,),
                    )
                    plan_row = await cur.fetchone()
                    if plan_row is None or not plan_row["itinerary"]:
                        await tx_conn.execute("ROLLBACK")
                        return {"ok": False, "error": "invalid_target_state", **ver_extra}

                    try:
                        raw_itinerary = json.loads(
                            plan_row["itinerary"], object_pairs_hook=_unique_plan_keys
                        )
                        itinerary = Itinerary.model_validate(raw_itinerary)
                        dumped_itinerary = json.loads(itinerary.model_dump_json())
                        if _has_unpreserved_keys(raw_itinerary, dumped_itinerary):
                            await tx_conn.execute("ROLLBACK")
                            return {"ok": False, "error": "invalid_target_state", **ver_extra}

                        if plan_row["requirements"]:
                            raw_requirements = json.loads(
                                plan_row["requirements"], object_pairs_hook=_unique_plan_keys
                            )
                            requirements = Requirements.model_validate(raw_requirements)
                            dumped_requirements = json.loads(requirements.model_dump_json())
                            if _has_unpreserved_keys(raw_requirements, dumped_requirements):
                                await tx_conn.execute("ROLLBACK")
                                return {
                                    "ok": False,
                                    "error": "invalid_target_state",
                                    **ver_extra,
                                }
                        else:
                            requirements = Requirements()
                    except (ValueError, TypeError):
                        await tx_conn.execute("ROLLBACK")
                        return {"ok": False, "error": "invalid_target_state", **ver_extra}

                    # 5. Enforce entity uniqueness, intervening entity history guard, and 2000 cap.
                    if any(entry.id == target["entity_id"] for entry in itinerary.expenses):
                        await tx_conn.execute("ROLLBACK")
                        return {"ok": False, "error": "entity_exists", **ver_extra}

                    if is_v020:
                        entity_id = str(target["entity_id"])
                        checked_version_ids: list[str] = []
                        for hist_row in lineage_rows[base_idx:-1]:
                            checked_version_ids.append(str(hist_row["id"]))
                            hist_ids = _extract_plan_expense_ids(hist_row["itinerary"])
                            if hist_ids is None:
                                await tx_conn.execute("ROLLBACK")
                                return {
                                    "ok": False,
                                    "error": "unprovable_ancestor",
                                    "current_revision_id": current_head_id,
                                    **ver_extra,
                                }
                            if entity_id in hist_ids:
                                await tx_conn.execute("ROLLBACK")
                                return {
                                    "ok": False,
                                    "error": "entity_history_conflict",
                                    **ver_extra,
                                }
                        if checked_version_ids:
                            placeholders = ",".join("?" for _ in checked_version_ids)
                            cur = await tx_conn.execute(
                                f"SELECT 1 FROM exchange_operation_receipts "
                                f"WHERE session_id = ? AND branch_id = ? AND entity_id = ? "
                                f"  AND result_version_id IN ({placeholders}) LIMIT 1",
                                (
                                    target["travel_id"],
                                    target["branch_id"],
                                    entity_id,
                                    *checked_version_ids,
                                ),
                            )
                            if await cur.fetchone() is not None:
                                await tx_conn.execute("ROLLBACK")
                                return {
                                    "ok": False,
                                    "error": "entity_history_conflict",
                                    **ver_extra,
                                }

                    if len(itinerary.expenses) >= MAX_BRANCH_EXPENSES:
                        await tx_conn.execute("ROLLBACK")
                        return {"ok": False, "error": "expense_limit_exceeded", **ver_extra}

                    # 6. Apply existing domain add_expense_with_id + sync_markdown.
                    expense_input = ExpenseInput(
                        title=payload["title"],
                        amount=Decimal(payload["amount_cents"]).scaleb(-2),
                        category=payload["category"],
                        day=payload["day"],
                        activity_id=payload["activity_id"],
                        notes=payload["notes"],
                        receipt_ids=payload["receipt_ids"],
                        allow_shared_receipts=payload["allow_shared_receipts"],
                        budget_item_id=payload["budget_item_id"],
                        settles_budget=payload["settles_budget"],
                    )
                    add_expense_with_id(itinerary, target["entity_id"], expense_input)
                    new_markdown = sync_markdown(
                        plan_row["markdown"] or "", itinerary, requirements
                    )

                    new_version_id = uuid.uuid4().hex[:12]
                    next_seq = int(head_row["seq"]) + 1
                    now_local = datetime.now().isoformat(timespec="seconds")
                    now_utc = datetime.now(UTC).isoformat()

                    # 7. Atomically commit versions (checkpoint_id=NULL) + plans + sessions +
                    # exchange_operation_receipts on the exclusive connection.
                    await tx_conn.execute(
                        "INSERT INTO versions(id, branch_id, seq, summary, detail_level, trigger, "
                        "checkpoint_id, parent_version_id, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 'exchange_receive', NULL, ?, ?)",
                        (
                            new_version_id,
                            target["branch_id"],
                            next_seq,
                            f"同步记账：{payload['title']}",
                            head_row["detail_level"],
                            current_head_id,
                            now_local,
                        ),
                    )
                    if on_after_version_insert is not None:
                        await _maybe_await(on_after_version_insert())
                    await tx_conn.execute(
                        "INSERT INTO plans(version_id, markdown, citations, todos, searched_at, "
                        "itinerary, requirements) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            new_version_id,
                            new_markdown,
                            plan_row["citations"],
                            plan_row["todos"],
                            plan_row["searched_at"],
                            itinerary.model_dump_json(),
                            requirements.model_dump_json(),
                        ),
                    )
                    await tx_conn.execute(
                        "UPDATE sessions SET updated_at = ? WHERE id = ?",
                        (now_local, target["travel_id"]),
                    )
                    await tx_conn.execute(
                        "INSERT INTO exchange_operation_receipts("
                        "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                        "intent_sha256, canonical_intent_json, effect, result_version_id, "
                        "session_id, branch_id, entity_id, origin_direction, committed_at, "
                        "merge_mode, base_revision_id, applied_onto_revision_id"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, 'changed', ?, ?, ?, ?, 'received', ?, "
                        "?, ?, ?)",
                        (
                            op["dataset_id"],
                            op["source_device_id"],
                            op["operation_id"],
                            command["kind"],
                            CANONICAL_PROFILE,
                            intent_sha256,
                            canonical_text,
                            new_version_id,
                            target["travel_id"],
                            target["branch_id"],
                            target["entity_id"],
                            now_utc,
                            committed_merge_mode,
                            committed_base_rev_id,
                            committed_applied_onto_rev_id,
                        ),
                    )

                    if on_before_commit is not None:
                        await _maybe_await(on_before_commit())
                    await _commit_exchange_transaction(
                        tx_conn,
                        partial(on_tx_committed, new_version_id) if on_tx_committed else None,
                    )
            except BaseException:
                if tx_conn.in_transaction:
                    await tx_conn.execute("ROLLBACK")
                    if on_tx_rolled_back is not None:
                        on_tx_rolled_back()
                raise
        finally:
            await tx_conn.close()

        if replayed_receipt is not None:
            if graph is not None:
                await recover_exchange_checkpoint(store, graph, target["branch_id"])
            return {
                "ok": True,
                "replayed": True,
                "state": "committed",
                "receipt": replayed_receipt,
                **ver_extra,
            }

        assert new_version_id is not None
        if on_after_commit_before_reply is not None:
            await _maybe_await(on_after_commit_before_reply(new_version_id))

        if graph is not None:
            await recover_exchange_checkpoint(store, graph, target["branch_id"])

        receipt_out: dict[str, Any] = {
            "operation": dict(op),
            "kind": command["kind"],
            "canonical_profile": CANONICAL_PROFILE,
            "intent_sha256": intent_sha256,
            "effect": "changed",
            "result_revision_id": new_version_id,
            "travel_id": target["travel_id"],
            "branch_id": target["branch_id"],
            "entity_id": target["entity_id"],
            "origin_direction": "received",
        }
        if is_v020:
            receipt_out["receipt_format"] = "v0.2.0"
            receipt_out["merge_mode"] = committed_merge_mode
            receipt_out["base_revision_id"] = committed_base_rev_id
            receipt_out["applied_onto_revision_id"] = committed_applied_onto_rev_id

        return {
            "ok": True,
            "replayed": False,
            "state": "committed",
            "receipt": receipt_out,
            **ver_extra,
        }
