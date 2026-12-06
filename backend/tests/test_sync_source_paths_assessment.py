"""Reproducible feasibility comparison for bringing existing desktop trips into sync scope.

Evaluates Roadmap Item 8 on temporary fictional trips created through the normal
FastAPI application routes (sessions, chat plan generation, expenses, branch fork),
comparing two paths without modifying any production UI, runtime, or contracts:

- Path A: Direct authorization on the source application SQLite database.
- Path B: Explicit independent copy created via D1 backup/restore (`desktop.backup`).

Covers all four required lifecycle scenarios and verifies which ledger changes:
1. Continuing edits on both sides (source DB, copy/desktop, and mobile).
2. Re-import / re-authorization (including Path B same-`dataset_id` collision vs
   new-`dataset_id` + rebind).
3. Old paired phone reconnecting after restart or copy switch.
4. Revoking the paired device and subsequent desktop edits.

Safety boundary:
- Uses only pytest `tmp_path` temporary SQLite databases and offline fake LLM/search.
- Never opens personal databases or reads `.env`.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FakeLLM, FakeSearch
from fastapi import FastAPI

from app.agents.checkpoint import open_checkpointer
from app.agents.graph import build_graph
from app.api import routes_chat, routes_export, routes_itinerary, routes_session, routes_system
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.storage.database import create_connection
from app.storage.session_store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.scripts.handoff_database import (  # noqa: E402
    HANDOFF_APPLICATION_ID,
    HANDOFF_FORMAT,
    validate_handoff_database,
)
from desktop import backup as d1_backup  # noqa: E402
from desktop import runtime as desktop_runtime  # noqa: E402
from desktop.lan_pairing import (  # noqa: E402
    SCOPE_VERSION_V2,
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)

# ---------------------------------------------------------------------------
# Normal-application FastAPI helpers (real routes + SQLite checkpointer)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _open_normal_app_client(db_path: Path):
    """Open the real FastAPI session/chat/itinerary routers against an explicit temp SQLite DB."""
    conn = await create_connection(db_path)
    settings = Settings(_env_file=None, amap_api_key=None)
    try:
        async with open_checkpointer(db_path) as checkpointer:
            graph = build_graph(
                FakeLLM(), FakeSearch(), settings=settings, checkpointer=checkpointer
            )
            app = FastAPI()
            app.state.store = SessionStore(conn)
            app.state.graph = graph
            app.dependency_overrides[get_settings] = lambda: settings
            register_exception_handlers(app)
            for router in (
                routes_session,
                routes_chat,
                routes_itinerary,
                routes_export,
                routes_system,
            ):
                app.include_router(router.router)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://normal-app.local",
            ) as client:
                yield client, app.state.store
    finally:
        await conn.close()


def _create_normal_app_fictional_trip(db_path: Path) -> dict[str, Any]:
    """Create a temp fictional trip, forked branch, and initial expense via real normal-app API."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            sess_resp = await client.post("/api/sessions", json={"title": "虚构苏州三日游"})
            assert sess_resp.status_code == 200, sess_resp.text
            sess = sess_resp.json()
            travel_id = sess["session"]["id"]
            main_branch_id = sess["branches"][0]["id"]

            chat_resp = await client.post(
                "/api/chat",
                json={
                    "message": "虚构苏州三日游",
                    "session_id": travel_id,
                    "branch_id": main_branch_id,
                },
            )
            assert chat_resp.status_code == 200, chat_resp.text
            first_version_id = chat_resp.json()["version_id"]

            # Fork a second branch before adding the main-branch expense so both branches differ.
            fork_resp = await client.post(
                f"/api/sessions/{travel_id}/branches",
                json={
                    "title": "虚构园林备选",
                    "parent_branch_id": main_branch_id,
                    "fork_version_id": first_version_id,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            fork_branch_id = next(
                b["id"] for b in fork_resp.json()["items"] if b["id"] != main_branch_id
            )
            fork_versions = (await client.get(f"/api/branches/{fork_branch_id}/versions")).json()[
                "items"
            ]
            fork_head_id = fork_versions[-1]["id"]

            # Record one desktop-originated expense on the main branch via normal-app API.
            exp_resp = await client.post(
                f"/api/versions/{first_version_id}/expenses",
                json={
                    "title": "虚构评弹茶座",
                    "amount": "86.35",
                    "category": "meal",
                    "request_id": "normal-app-initial-expense",
                },
            )
            assert exp_resp.status_code == 200, exp_resp.text
            exp_detail = exp_resp.json()
            main_head_id = exp_detail["version"]["id"]
            initial_expense = exp_detail["itinerary"]["expenses"][0]

            return {
                "travel_id": travel_id,
                "title": "虚构苏州三日游",
                "main_branch_id": main_branch_id,
                "main_head_id": main_head_id,
                "fork_branch_id": fork_branch_id,
                "fork_head_id": fork_head_id,
                "initial_expense_id": initial_expense["id"],
                "initial_expense_cents": initial_expense["amount_cents"],
            }

    return asyncio.run(_run())


def _normal_app_add_expense(
    db_path: Path,
    *,
    branch_id: str,
    title: str,
    amount: str,
    request_id: str,
    category: str = "meal",
) -> dict[str, Any]:
    """Add an expense on the latest head of branch_id via the normal FastAPI app."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            versions = (await client.get(f"/api/branches/{branch_id}/versions")).json()["items"]
            head_id = versions[-1]["id"]
            resp = await client.post(
                f"/api/versions/{head_id}/expenses",
                json={
                    "title": title,
                    "amount": amount,
                    "category": category,
                    "request_id": request_id,
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    return asyncio.run(_run())


def _normal_app_edit_expense_amount(
    db_path: Path,
    *,
    branch_id: str,
    expense_id: str,
    new_amount: str,
    new_title: str | None = None,
) -> dict[str, Any]:
    """Edit an existing expense on the latest head of branch_id via normal FastAPI PUT."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            versions = (await client.get(f"/api/branches/{branch_id}/versions")).json()["items"]
            head_id = versions[-1]["id"]
            detail = (await client.get(f"/api/versions/{head_id}")).json()
            target = next(e for e in detail["itinerary"]["expenses"] if e["id"] == expense_id)
            payload = {
                "title": new_title if new_title is not None else target["title"],
                "amount": new_amount,
                "category": target["category"],
                "day": target.get("day"),
                "activity_id": target.get("activity_id"),
                "notes": target.get("notes") or "",
                "receipt_ids": target.get("receipt_ids") or [],
                "budget_item_id": target.get("budget_item_id"),
                "settles_budget": bool(target.get("settles_budget", False)),
            }
            resp = await client.put(
                f"/api/versions/{head_id}/expenses/{expense_id}",
                json=payload,
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    return asyncio.run(_run())


def _normal_app_read_branch_head(db_path: Path, branch_id: str) -> dict[str, Any]:
    """Read the latest version detail via normal FastAPI GET endpoints."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            versions = (await client.get(f"/api/branches/{branch_id}/versions")).json()["items"]
            head_id = versions[-1]["id"]
            resp = await client.get(f"/api/versions/{head_id}")
            assert resp.status_code == 200, resp.text
            return resp.json()

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# Controlled temp-experiment helpers (never mutating production validation)
# ---------------------------------------------------------------------------


def _stamp_temp_db_for_controlled_experiment(
    db_path: Path,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
) -> None:
    """Stamp temp SQLite DB with handoff metadata so unmodified ForegroundPairingServer opens it.

    This is strictly a test-harness shim used AFTER verifying that raw normal-app DBs and raw D1
    restored copies are rejected by `validate_handoff_database`. Production code is unchanged.
    """
    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(f"PRAGMA application_id = {HANDOFF_APPLICATION_ID}")
        db.execute(
            "CREATE TABLE IF NOT EXISTS handoff_trip_meta ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "handoff_format TEXT NOT NULL, "
            "fixture_database_sha256 TEXT NOT NULL, "
            "dataset_id TEXT NOT NULL, "
            "travel_id TEXT NOT NULL, "
            "branch_id TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        db.execute(
            "INSERT OR REPLACE INTO handoff_trip_meta("
            "id, handoff_format, fixture_database_sha256, dataset_id, travel_id, "
            "branch_id, created_at"
            ") VALUES (1, ?, ?, ?, ?, ?, ?)",
            (
                HANDOFF_FORMAT,
                digest,
                dataset_id,
                travel_id,
                branch_id,
                datetime.now(UTC).isoformat(),
            ),
        )
        checkpoint = db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
        assert checkpoint is not None and checkpoint[0] == 0 and checkpoint[1] == checkpoint[2]
    validate_handoff_database(db_path)


def _inspect_ledger(db_path: Path, branch_id: str) -> dict[str, Any]:
    """Read-only SQLite snapshot of a branch's expenses, receipts, and outbox queue."""
    with closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    ) as db:
        db.row_factory = sqlite3.Row
        head = db.execute(
            "SELECT v.id, v.seq, p.itinerary FROM versions v "
            "JOIN plans p ON p.version_id = v.id "
            "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
        assert head is not None
        itinerary = json.loads(head["itinerary"] or "{}")
        expenses = itinerary.get("expenses") or []
        receipts = [
            dict(r)
            for r in db.execute(
                "SELECT dataset_id, source_device_id, operation_id, entity_id, result_version_id "
                "FROM exchange_operation_receipts WHERE branch_id = ? "
                "ORDER BY committed_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        outbound = [
            dict(r)
            for r in db.execute(
                "SELECT dataset_id, source_device_id, operation_id, entity_id, delivery_state, "
                "       origin_dataset_id, origin_operation_id "
                "FROM exchange_outbound_operations WHERE branch_id = ? "
                "ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        return {
            "head_revision_id": str(head["id"]),
            "head_seq": int(head["seq"]),
            "expenses": [
                {"id": e["id"], "title": e["title"], "amount_cents": int(e["amount_cents"])}
                for e in expenses
            ],
            "total_cents": sum(int(e["amount_cents"]) for e in expenses),
            "receipts": receipts,
            "outbound": outbound,
        }


# ---------------------------------------------------------------------------
# Pairing & LAN HTTPS reference mobile client helpers
# ---------------------------------------------------------------------------


def _control_post(state_dir: Path, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    info = json.loads((state_dir / "control.json").read_text(encoding="utf-8"))
    conn = http.client.HTTPConnection(info["control_host"], info["control_port"], timeout=10.0)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(
            "POST",
            path,
            body=payload,
            headers={
                "X-Control-Token": info["control_token"],
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read(256 * 1024).decode("utf-8"))
    finally:
        conn.close()


def _pair_and_authorize_mobile(
    server: ForegroundPairingServer,
    *,
    state_dir: Path,
    device_id: str,
    source_device_id: str,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
) -> dict[str, Any]:
    """Complete mutual-SAS pairing + explicit desktop exchange authorization (all perms)."""
    status, opened = _control_post(state_dir, "/control/pairing/open", {"ttl_seconds": 120})
    assert status == 200 and opened["ok"] is True
    session = opened["pairing_session"]

    client_nonce = "a" * 32
    code, req_body = pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method="POST",
        path="/pair/request",
        body={
            "pairing_session_id": session["pairing_session_id"],
            "pairing_code": session["pairing_code"],
            "device_id": device_id,
            "device_name": "Reference Mobile",
            "client_nonce": client_nonce,
        },
    )
    assert code == 200 and req_body["ok"] is True
    sas_code = compute_sas_code(
        pairing_code=session["pairing_code"],
        cert_sha256=server.cert_sha256,
        pairing_session_id=session["pairing_session_id"],
        device_id=device_id,
        client_nonce=client_nonce,
        server_nonce=req_body["server_nonce"],
    )
    assert sas_code == req_body["sas_code"]

    code, approved = _control_post(
        state_dir,
        "/control/pairing/approve",
        {"request_id": req_body["request_id"], "sas_code": sas_code},
    )
    assert code == 200 and approved["ok"] is True

    code, completed = pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method="POST",
        path="/pair/complete",
        body={
            "request_id": req_body["request_id"],
            "device_id": device_id,
            "client_nonce": client_nonce,
            "sas_code": sas_code,
        },
    )
    assert code == 200 and completed["ok"] is True
    token = str(completed["device_token"])

    code, bound = _control_post(
        state_dir,
        "/control/devices/bind-exchange",
        {
            "device_id": device_id,
            "dataset_id": dataset_id,
            "source_device_id": source_device_id,
            "travel_id": travel_id,
            "branch_id": branch_id,
            "can_write": True,
            "can_lookup_receipt": True,
            "can_read_expense_snapshot": True,
            "can_read_itinerary_snapshot": True,
        },
    )
    assert code == 200 and bound["ok"] is True
    return {
        "device_id": device_id,
        "source_device_id": source_device_id,
        "token": token,
        "grant_version": str(bound["grant"]["grant_version"]),
    }


def _mobile_headers(
    mobile: dict[str, Any],
    *,
    grant_version: str | None = None,
    include_scope_v2: bool = True,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {mobile['token']}",
        "X-Device-Id": mobile["device_id"],
    }
    if include_scope_v2:
        headers["X-Exchange-Scope-Version"] = SCOPE_VERSION_V2
    if grant_version is not None:
        headers["X-Exchange-Grant-Version"] = grant_version
    return headers


def _expense_create_command(
    *,
    dataset_id: str,
    source_device_id: str,
    operation_id: str,
    travel_id: str,
    branch_id: str,
    entity_id: str,
    expected_revision_id: str,
    title: str,
    amount_cents: int,
    category: str = "meal",
) -> dict[str, Any]:
    return {
        "profile": "p1-host-control-1",
        "kind": "expense.create",
        "operation": {
            "dataset_id": dataset_id,
            "source_device_id": source_device_id,
            "operation_id": operation_id,
        },
        "target": {
            "travel_id": travel_id,
            "branch_id": branch_id,
            "entity_id": entity_id,
        },
        "expected_revision_id": expected_revision_id,
        "payload": {
            "title": title,
            "amount_cents": amount_cents,
            "currency": "CNY",
            "paid_on": None,
            "category": category,
            "day": None,
            "activity_id": None,
            "notes": "手机离线记账",
            "receipt_ids": [],
            "allow_shared_receipts": False,
            "budget_item_id": None,
            "settles_budget": False,
        },
    }


def _receipt_lookup_query(
    *,
    dataset_id: str,
    source_device_id: str,
    operation_id: str,
) -> dict[str, Any]:
    return {
        "profile": "p1-host-query-1",
        "kind": "receipt.lookup",
        "operation": {
            "dataset_id": dataset_id,
            "source_device_id": source_device_id,
            "operation_id": operation_id,
        },
    }


def _confirm_body_for_pull_item(item: dict[str, Any], *, mobile_rev: str) -> dict[str, Any]:
    cmd = json.loads(item["raw_command_json"])
    return {
        "ok": True,
        "state": "committed",
        "receipt": {
            "operation": {
                "dataset_id": item["dataset_id"],
                "source_device_id": item["source_device_id"],
                "operation_id": item["operation_id"],
            },
            "kind": "expense.patch",
            "canonical_profile": "p1-host-intent-c14n-1",
            "intent_sha256": item["intent_sha256"],
            "effect": "changed",
            "result_revision_id": mobile_rev,
            "synced_desktop_revision_id": item["source_revision_id"],
            "travel_id": cmd["target"]["travel_id"],
            "branch_id": cmd["target"]["branch_id"],
            "entity_id": item["entity_id"],
            "origin_direction": "received",
        },
    }


def _mobile_call(
    server: ForegroundPairingServer,
    mobile: dict[str, Any],
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    grant_version: str | None = None,
    include_scope_v2: bool = True,
) -> tuple[int, dict[str, Any]]:
    return pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method=method,
        path=path,
        body=body,
        headers=_mobile_headers(
            mobile,
            grant_version=grant_version,
            include_scope_v2=include_scope_v2,
        ),
    )


# ---------------------------------------------------------------------------
# 1. Preflight & Identity Gap Verification
# ---------------------------------------------------------------------------


def test_preflight_normal_app_db_and_d1_copy_rejected_by_current_handoff_gate(tmp_path: Path):
    """Verify exact current-code gaps on both a normal-app DB and a D1 restored copy."""
    source_dir = tmp_path / "source-app"
    source_dir.mkdir(mode=0o700)
    source_db = source_dir / "travel.sqlite"

    trip = _create_normal_app_fictional_trip(source_db)
    assert trip["initial_expense_cents"] == 8635

    # Inspect raw normal-app SQLite metadata: exchange tables already exist, handoff gate does not.
    with closing(sqlite3.connect(source_db)) as db:
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    assert app_id == 0
    assert {"exchange_operation_receipts", "exchange_outbound_operations"} <= tables
    assert "handoff_trip_meta" not in tables

    # Gap 1 (Path A): raw normal-app DB is rejected by current validate_handoff_database & server.
    with pytest.raises(ValueError, match="invalid_handoff_database"):
        validate_handoff_database(source_db)
    with pytest.raises(ValueError, match="invalid_handoff_database"):
        ForegroundPairingServer(
            state_dir=tmp_path / "pairing-raw-a",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
        )

    # Record a desktop.runtime `application` owner sidecar on source_db to check owner isolation.
    app_selection = {
        "profile": "application",
        "mode": desktop_runtime.mode(),
        "project": str(REPO_ROOT),
        "backend_cwd": str(REPO_ROOT / "backend"),
        "database": str(source_db.resolve()),
    }
    with desktop_runtime.database_lock(app_selection):
        owner_file = source_db.with_name(source_db.name + ".travelflow-owner.json")
        assert owner_file.is_file()

    # Opening the same source_db under `application-qa` profile is blocked by owner metadata.
    qa_selection = {**app_selection, "profile": "application-qa"}
    with pytest.raises(RuntimeError, match="数据库已归属其他运行方式或项目位置"):
        desktop_runtime.check_database_owner(qa_selection)

    # Gap 2 (Path B): real D1 create_backup + restore_backup produces a clean copy WITHOUT owner
    # sidecar, preserves identical (travel_id, branch_id, revision_id), and fails handoff gate.
    backup_pkg = tmp_path / "d1-backup-pkg"
    d1_backup.create_backup(source_db, backup_pkg)
    copy_dir = tmp_path / "d1-restored-copy"
    restored = d1_backup.restore_backup(backup_pkg, copy_dir)
    copy_db = Path(restored["path"])
    assert copy_db.is_file()
    assert not copy_db.with_name(copy_db.name + ".travelflow-owner.json").exists()

    # IDs inside SQLite are preserved verbatim by D1 sqlite3.backup().
    source_ledger = _inspect_ledger(source_db, trip["main_branch_id"])
    copy_ledger = _inspect_ledger(copy_db, trip["main_branch_id"])
    assert copy_ledger == source_ledger

    with pytest.raises(ValueError, match="invalid_handoff_database"):
        validate_handoff_database(copy_db)


# ---------------------------------------------------------------------------
# 2. Path A: Direct Authorization on Source Application DB
# ---------------------------------------------------------------------------


def test_path_a_direct_source_db_authorization_lifecycle(tmp_path: Path):
    """Verify Path A (source DB direct authorization) across all 4 required scenarios."""
    source_dir = tmp_path / "path-a-source"
    source_dir.mkdir(mode=0o700)
    source_db = source_dir / "travel.sqlite"
    state_dir = tmp_path / "path-a-pairing-state"

    trip = _create_normal_app_fictional_trip(source_db)
    dataset_id = "dataset-path-a-source-1"
    travel_id = trip["travel_id"]
    main_branch_id = trip["main_branch_id"]
    fork_branch_id = trip["fork_branch_id"]

    # Controlled temp-experiment shim (production validation unchanged).
    _stamp_temp_db_for_controlled_experiment(
        source_db,
        dataset_id=dataset_id,
        travel_id=travel_id,
        branch_id=main_branch_id,
    )

    server = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
    )
    server.start()
    try:
        mobile = _pair_and_authorize_mobile(
            server,
            state_dir=state_dir,
            device_id="paired-phone-a",
            source_device_id="mobile-device-a",
            dataset_id=dataset_id,
            travel_id=travel_id,
            branch_id=main_branch_id,
        )
        gv1 = mobile["grant_version"]

        # Step 1: Mobile submits expense.create (17.23 CNY) -> writes directly into Source DB.
        code, created = _mobile_call(
            server,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_command(
                dataset_id=dataset_id,
                source_device_id=mobile["source_device_id"],
                operation_id="op-a-mobile-1",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-a-mobile-1",
                expected_revision_id=trip["main_head_id"],
                title="平江路苏式面",
                amount_cents=1723,
            ),
        )
        assert code == 200 and created["ok"] is True
        rev_after_mobile = created["receipt"]["result_revision_id"]

        # Normal-app API immediately sees the mobile expense in the SAME source ledger.
        normal_head = _normal_app_read_branch_head(source_db, main_branch_id)
        assert normal_head["version"]["id"] == rev_after_mobile
        assert sum(e["amount_cents"] for e in normal_head["itinerary"]["expenses"]) == 8635 + 1723
        # Unrelated forked branch is completely untouched.
        assert _inspect_ledger(source_db, fork_branch_id)["total_cents"] == 0

        # Step 2 (两边继续编辑):
        # 2a. Normal-app desktop adds a local expense (35.00 CNY) on Source DB -> 138.58 CNY.
        desktop_added = _normal_app_add_expense(
            source_db,
            branch_id=main_branch_id,
            title="拙政园门票",
            amount="35.00",
            request_id="req-a-desktop-ticket",
            category="ticket",
        )
        rev_after_desktop_add = desktop_added["version"]["id"]
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 8635 + 1723 + 3500

        # 2b. Mobile tries to create a second expense using stale rev_after_mobile -> 409 conflict.
        code, stale_resp = _mobile_call(
            server,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_command(
                dataset_id=dataset_id,
                source_device_id=mobile["source_device_id"],
                operation_id="op-a-mobile-stale",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-a-mobile-stale",
                expected_revision_id=rev_after_mobile,
                title="过时基线咖啡",
                amount_cents=2800,
            ),
        )
        assert code == 409 and stale_resp["error"] == "baseline_conflict"
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 13858

        # 2c. Normal-app desktop edits mobile expense (17.23 -> 21.50) -> 142.85 CNY + outbox.
        desktop_edited = _normal_app_edit_expense_amount(
            source_db,
            branch_id=main_branch_id,
            expense_id="exp-a-mobile-1",
            new_amount="21.50",
        )
        assert desktop_edited["version"]["id"] != rev_after_desktop_add
        ledger_after_edit = _inspect_ledger(source_db, main_branch_id)
        assert ledger_after_edit["total_cents"] == 8635 + 2150 + 3500  # 14285
        assert len(ledger_after_edit["outbound"]) == 1
        assert ledger_after_edit["outbound"][0]["delivery_state"] == "unsent"

        # 2d. Mobile pulls and confirms the desktop amount correction.
        code, pulled = _mobile_call(
            server,
            mobile,
            "POST",
            "/exchange/expense-patch/pull",
            grant_version=gv1,
            body={},
        )
        assert code == 200 and pulled["ok"] is True
        assert len(pulled["items"]) == 1
        patch_op = pulled["items"][0]
        assert json.loads(patch_op["raw_command_json"])["patch"]["amount_cents"] == 2150

        code, confirmed = _mobile_call(
            server,
            mobile,
            "POST",
            "/exchange/expense-patch/confirm",
            grant_version=gv1,
            body=_confirm_body_for_pull_item(patch_op, mobile_rev="mobile-rev-a-2"),
        )
        assert code == 200 and confirmed["ok"] is True and confirmed["confirmed"] is True
        assert _inspect_ledger(source_db, main_branch_id)["outbound"][0]["delivery_state"] == (
            "confirmed"
        )

        # Step 3 (重复导入 / 重复授权 on Path A):
        # Re-authorizing the same target keeps the SINGLE Source DB ledger and bumps grant_version.
        code, rebound = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": mobile["device_id"],
                "dataset_id": dataset_id,
                "source_device_id": mobile["source_device_id"],
                "travel_id": travel_id,
                "branch_id": main_branch_id,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert code == 200 and rebound["ok"] is True
        gv2 = str(rebound["grant"]["grant_version"])
        assert gv2 != gv1
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 14285

        # Stale gv1 is rejected cleanly with 409 grant_version_mismatch.
        code, mismatch = _mobile_call(
            server,
            mobile,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=gv1,
        )
        assert code == 409 and mismatch["error"] == "grant_version_mismatch"
    finally:
        server.stop()

    # Step 4 (旧手机重连 after server restart on the same Source DB + state_dir):
    restarted = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
    )
    restarted.start()
    try:
        code, scope_body = _mobile_call(restarted, mobile, "GET", "/exchange/scope")
        assert code == 200 and scope_body["ok"] is True
        scope = scope_body["scope"]
        assert scope["dataset_id"] == dataset_id
        assert scope["travel_id"] == travel_id
        assert scope["branch_id"] == main_branch_id
        assert scope["grant_version"] == gv2

        code, receipt_body = _mobile_call(
            restarted,
            mobile,
            "POST",
            "/exchange/receipt-lookup",
            grant_version=gv2,
            body=_receipt_lookup_query(
                dataset_id=dataset_id,
                source_device_id=mobile["source_device_id"],
                operation_id="op-a-mobile-1",
            ),
        )
        assert code == 200 and receipt_body["ok"] is True
        assert receipt_body["state"] == "committed"
        assert receipt_body["receipt"]["result_revision_id"] == rev_after_mobile

        code, exp_snap = _mobile_call(
            restarted,
            mobile,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=gv2,
        )
        assert code == 200 and exp_snap["ok"] is True
        assert sum(e["amount_cents"] for e in exp_snap["snapshot"]["expenses"]) == 14285

        code, itin_snap = _mobile_call(
            restarted,
            mobile,
            "GET",
            "/exchange/itinerary-snapshot",
            grant_version=gv2,
        )
        assert code == 200 and itin_snap["ok"] is True
        assert len(itin_snap["snapshot"]["days"]) == 3

        # Step 5 (撤权后):
        code, revoked = _control_post(
            state_dir,
            "/control/devices/revoke",
            {"device_id": mobile["device_id"]},
        )
        assert code == 200 and revoked["ok"] is True

        # All mobile endpoints immediately fail with 403 device_revoked.
        for method, path, body in (
            ("GET", "/exchange/scope", None),
            ("GET", "/exchange/expense-snapshot", None),
            ("GET", "/exchange/itinerary-snapshot", None),
            ("POST", "/exchange/expense-patch/pull", {}),
            (
                "POST",
                "/exchange/receipt-lookup",
                _receipt_lookup_query(
                    dataset_id=dataset_id,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-a-mobile-1",
                ),
            ),
        ):
            r_code, r_body = _mobile_call(
                restarted,
                mobile,
                method,
                path,
                grant_version=gv2 if path != "/exchange/scope" else None,
                body=body,
            )
            assert r_code == 403 and r_body["error"] == "device_revoked", (path, r_code, r_body)

        # Source DB keeps all previously committed mobile expenses and receipts.
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 14285

        # Empirical finding: editing the previously mobile-created expense amount AFTER revoke
        # still updates Source DB (142.85 -> 146.35) AND appends a new `unsent` outbox row because
        # `find_received_expense_origin` checks `exchange_operation_receipts`, not `pairing.sqlite`.
        _normal_app_edit_expense_amount(
            source_db,
            branch_id=main_branch_id,
            expense_id="exp-a-mobile-1",
            new_amount="25.00",
        )
        post_revoke = _inspect_ledger(source_db, main_branch_id)
        assert post_revoke["total_cents"] == 8635 + 2500 + 3500  # 14635
        assert [row["delivery_state"] for row in post_revoke["outbound"]] == [
            "confirmed",
            "unsent",
        ]

        # The revoked phone still cannot pull the newly enqueued outbox patch.
        code, denied_pull = _mobile_call(
            restarted,
            mobile,
            "POST",
            "/exchange/expense-patch/pull",
            grant_version=gv2,
            body={},
        )
        assert code == 403 and denied_pull["error"] == "device_revoked"
    finally:
        restarted.stop()


# ---------------------------------------------------------------------------
# 3. Path B: Explicit Independent Copy via D1 Backup + Restore
# ---------------------------------------------------------------------------


def test_path_b_independent_d1_copy_lifecycle_and_reimport(tmp_path: Path):
    """Verify Path B (explicit D1 independent copy) across all 4 required scenarios."""
    source_dir = tmp_path / "path-b-source"
    source_dir.mkdir(mode=0o700)
    source_db = source_dir / "travel.sqlite"
    state_dir = tmp_path / "path-b-pairing-state"

    trip = _create_normal_app_fictional_trip(source_db)
    travel_id = trip["travel_id"]
    main_branch_id = trip["main_branch_id"]
    fork_branch_id = trip["fork_branch_id"]

    # Create independent Copy 1 via real D1 create_backup + restore_backup.
    d1_backup.create_backup(source_db, tmp_path / "backup-1")
    copy1_db = Path(d1_backup.restore_backup(tmp_path / "backup-1", tmp_path / "copy-1")["path"])
    dataset_copy1 = "dataset-path-b-copy-1"
    _stamp_temp_db_for_controlled_experiment(
        copy1_db,
        dataset_id=dataset_copy1,
        travel_id=travel_id,
        branch_id=main_branch_id,
    )

    server1 = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=copy1_db,
    )
    server1.start()
    try:
        mobile = _pair_and_authorize_mobile(
            server1,
            state_dir=state_dir,
            device_id="paired-phone-b",
            source_device_id="mobile-device-b",
            dataset_id=dataset_copy1,
            travel_id=travel_id,
            branch_id=main_branch_id,
        )
        gv1 = mobile["grant_version"]

        # Step 1: Mobile adds expense (17.23 CNY) -> ONLY Copy 1 changes; Source DB stays 86.35.
        code, created = _mobile_call(
            server1,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_command(
                dataset_id=dataset_copy1,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-mobile-1",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-b-mobile-1",
                expected_revision_id=trip["main_head_id"],
                title="平江路苏式面",
                amount_cents=1723,
            ),
        )
        assert code == 200 and created["ok"] is True
        copy1_rev_after_mobile = created["receipt"]["result_revision_id"]

        assert _inspect_ledger(copy1_db, main_branch_id)["total_cents"] == 8635 + 1723  # 10358
        source_ledger_now = _inspect_ledger(source_db, main_branch_id)
        assert source_ledger_now["total_cents"] == 8635
        assert source_ledger_now["receipts"] == []
        assert source_ledger_now["outbound"] == []
        assert _inspect_ledger(copy1_db, fork_branch_id)["total_cents"] == 0
        assert _inspect_ledger(source_db, fork_branch_id)["total_cents"] == 0

        # Step 2 (两边继续编辑 -> split-brain divergence between Source DB and Copy 1):
        # 2a. User edits Source DB in normal app (+35.00 CNY) -> ONLY Source DB becomes 121.35.
        _normal_app_add_expense(
            source_db,
            branch_id=main_branch_id,
            title="拙政园门票（原库新增）",
            amount="35.00",
            request_id="req-b-source-ticket",
            category="ticket",
        )
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 8635 + 3500  # 12135
        assert _inspect_ledger(copy1_db, main_branch_id)["total_cents"] == 10358

        # 2b. Edit mobile expense amount (17.23 -> 21.50) in Copy 1 -> ONLY Copy 1 becomes 107.85.
        _normal_app_edit_expense_amount(
            copy1_db,
            branch_id=main_branch_id,
            expense_id="exp-b-mobile-1",
            new_amount="21.50",
        )
        copy1_ledger = _inspect_ledger(copy1_db, main_branch_id)
        source_ledger = _inspect_ledger(source_db, main_branch_id)
        assert copy1_ledger["total_cents"] == 8635 + 2150  # 10785
        assert len(copy1_ledger["outbound"]) == 1
        assert copy1_ledger["outbound"][0]["delivery_state"] == "unsent"
        # Source DB is still completely untouched by Copy 1's edit and outbox.
        assert source_ledger["total_cents"] == 12135
        assert source_ledger["receipts"] == []
        assert source_ledger["outbound"] == []
        assert copy1_ledger["head_revision_id"] != source_ledger["head_revision_id"]

        # Mobile pulls & confirms the Copy 1 patch cleanly.
        code, pulled = _mobile_call(
            server1,
            mobile,
            "POST",
            "/exchange/expense-patch/pull",
            grant_version=gv1,
            body={},
        )
        assert code == 200 and len(pulled["items"]) == 1
        code, confirmed = _mobile_call(
            server1,
            mobile,
            "POST",
            "/exchange/expense-patch/confirm",
            grant_version=gv1,
            body=_confirm_body_for_pull_item(pulled["items"][0], mobile_rev="mobile-rev-b-2"),
        )
        assert code == 200 and confirmed["ok"] is True and confirmed["confirmed"] is True

        # Add a second desktop amount edit on Copy 1 (21.50 -> 24.00) WITHOUT mobile pulling it yet,
        # leaving a live `unsent` outbound correction queued in Copy 1 (total 110.35).
        _normal_app_edit_expense_amount(
            copy1_db,
            branch_id=main_branch_id,
            expense_id="exp-b-mobile-1",
            new_amount="24.00",
        )
        copy1_before_reimport = _inspect_ledger(copy1_db, main_branch_id)
        assert copy1_before_reimport["total_cents"] == 8635 + 2400  # 11035
        assert [row["delivery_state"] for row in copy1_before_reimport["outbound"]] == [
            "confirmed",
            "unsent",
        ]
    finally:
        server1.stop()

    # Step 3 (旧手机重连 to Copy 1 after server restart):
    # Reconnects cleanly to Copy 1 (110.35), never seeing Source DB's 35.00 addition.
    server1_restarted = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=copy1_db,
    )
    server1_restarted.start()
    try:
        code, snap1 = _mobile_call(
            server1_restarted,
            mobile,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=gv1,
        )
        assert (
            code == 200 and sum(e["amount_cents"] for e in snap1["snapshot"]["expenses"]) == 11035
        )
        code, rec1 = _mobile_call(
            server1_restarted,
            mobile,
            "POST",
            "/exchange/receipt-lookup",
            grant_version=gv1,
            body=_receipt_lookup_query(
                dataset_id=dataset_copy1,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-mobile-1",
            ),
        )
        assert code == 200 and rec1["ok"] is True and rec1["state"] == "committed"
    finally:
        server1_restarted.stop()

    # Step 4 (重复导入 — create Copy 2 from the edited Source DB via real D1 backup + restore):
    # Copy 2 reflects Source DB (121.35: initial 86.35 + Source's 35.00), WITHOUT Copy 1's 21.50!
    d1_backup.create_backup(source_db, tmp_path / "backup-2")
    copy2_db = Path(d1_backup.restore_backup(tmp_path / "backup-2", tmp_path / "copy-2")["path"])
    copy2_initial = _inspect_ledger(copy2_db, main_branch_id)
    assert copy2_initial["total_cents"] == 12135
    assert copy2_initial["receipts"] == []
    assert copy2_initial["outbound"] == []

    # 4a. Sub-case B2a (UNSAFE ANTI-PATTERN: Copy 2 reuses SAME dataset_id without rebind):
    _stamp_temp_db_for_controlled_experiment(
        copy2_db,
        dataset_id=dataset_copy1,  # Reused!
        travel_id=travel_id,
        branch_id=main_branch_id,
    )
    server2_unsafe = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=copy2_db,
    )
    server2_unsafe.start()
    try:
        # Dangerous silent identity collision: GET /exchange/scope returns the EXACT SAME identity!
        code, scope_b2a = _mobile_call(server2_unsafe, mobile, "GET", "/exchange/scope")
        assert code == 200 and scope_b2a["ok"] is True
        assert scope_b2a["scope"]["dataset_id"] == dataset_copy1
        assert scope_b2a["scope"]["travel_id"] == travel_id
        assert scope_b2a["scope"]["branch_id"] == main_branch_id
        assert scope_b2a["scope"]["grant_version"] == gv1

        # Yet the already-confirmed mobile receipt has VANISHED in Copy 2!
        code, rec_b2a = _mobile_call(
            server2_unsafe,
            mobile,
            "POST",
            "/exchange/receipt-lookup",
            grant_version=gv1,
            body=_receipt_lookup_query(
                dataset_id=dataset_copy1,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-mobile-1",
            ),
        )
        assert code == 200 and rec_b2a["ok"] is True
        assert rec_b2a["state"] == "not_found_at_settled_read"

        # Copy 1's outbound patch queue ALSO vanished in Copy 2!
        code, pull_b2a = _mobile_call(
            server2_unsafe,
            mobile,
            "POST",
            "/exchange/expense-patch/pull",
            grant_version=gv1,
            body={},
        )
        assert code == 200 and pull_b2a["ok"] is True and pull_b2a["items"] == []

        # Expense snapshot silently drops mobile's 21.50 expense and shows Source's 35.00 instead!
        code, snap_b2a = _mobile_call(
            server2_unsafe,
            mobile,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=gv1,
        )
        assert code == 200
        snap_ids = {e["id"] for e in snap_b2a["snapshot"]["expenses"]}
        assert "exp-b-mobile-1" not in snap_ids
        assert sum(e["amount_cents"] for e in snap_b2a["snapshot"]["expenses"]) == 12135

        # Old phone trying to append on Copy 1's revision hits 409 baseline_conflict on Copy 2.
        code, conflict_b2a = _mobile_call(
            server2_unsafe,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_command(
                dataset_id=dataset_copy1,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-mobile-after-reimport-stale",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-b-mobile-stale",
                expected_revision_id=copy1_rev_after_mobile,
                title="旧副本基线写入",
                amount_cents=1200,
            ),
        )
        assert code == 409 and conflict_b2a["error"] == "baseline_conflict"
    finally:
        server2_unsafe.stop()

    # 4b. Sub-case B2b (SAFE REQUIREMENT: distinct dataset_id per copy + explicit rebind):
    dataset_copy2 = "dataset-path-b-copy-2"
    _stamp_temp_db_for_controlled_experiment(
        copy2_db,
        dataset_id=dataset_copy2,
        travel_id=travel_id,
        branch_id=main_branch_id,
    )
    server2_safe = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=copy2_db,
    )
    server2_safe.start()
    try:
        code, rebound = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": mobile["device_id"],
                "dataset_id": dataset_copy2,
                "source_device_id": mobile["source_device_id"],
                "travel_id": travel_id,
                "branch_id": main_branch_id,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert code == 200 and rebound["ok"] is True
        gv2 = str(rebound["grant"]["grant_version"])
        assert gv2 != gv1

        # Old phone carrying gv1 is immediately rejected (409 grant_version_mismatch).
        code, old_gv_rej = _mobile_call(
            server2_safe,
            mobile,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=gv1,
        )
        assert code == 409 and old_gv_rej["error"] == "grant_version_mismatch"

        # Legacy phone omitting grant_version but carrying old dataset_copy1 is ALSO rejected (403).
        code, legacy_ds_rej = _mobile_call(
            server2_safe,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=None,
            include_scope_v2=False,
            body=_expense_create_command(
                dataset_id=dataset_copy1,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-legacy-old-ds",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-b-legacy-old-ds",
                expected_revision_id=copy2_initial["head_revision_id"],
                title="旧数据集误投",
                amount_cents=950,
            ),
        )
        assert code == 403 and legacy_ds_rej["error"] == "unauthorized"

        # When old phone re-checks GET /exchange/scope, it explicitly observes NEW dataset_copy2.
        code, scope_b2b = _mobile_call(server2_safe, mobile, "GET", "/exchange/scope")
        assert code == 200 and scope_b2b["ok"] is True
        assert scope_b2b["scope"]["dataset_id"] == dataset_copy2
        assert scope_b2b["scope"]["grant_version"] == gv2

        # A new mobile write targeting dataset_copy2 updates ONLY Copy 2 (121.35 -> 130.85).
        code, copy2_write = _mobile_call(
            server2_safe,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv2,
            body=_expense_create_command(
                dataset_id=dataset_copy2,
                source_device_id=mobile["source_device_id"],
                operation_id="op-b-copy2-mobile-1",
                travel_id=travel_id,
                branch_id=main_branch_id,
                entity_id="exp-b-copy2-mobile-1",
                expected_revision_id=copy2_initial["head_revision_id"],
                title="山塘街糖粥",
                amount_cents=950,
            ),
        )
        assert code == 200 and copy2_write["ok"] is True
        assert _inspect_ledger(copy2_db, main_branch_id)["total_cents"] == 12135 + 950  # 13085
        # Neither Source DB nor Copy 1 changes!
        assert _inspect_ledger(source_db, main_branch_id)["total_cents"] == 12135
        assert _inspect_ledger(copy1_db, main_branch_id)["total_cents"] == 11035

        # Step 5 (撤权后 on Path B):
        code, revoked = _control_post(
            state_dir,
            "/control/devices/revoke",
            {"device_id": mobile["device_id"]},
        )
        assert code == 200 and revoked["ok"] is True

        code, denied_scope = _mobile_call(server2_safe, mobile, "GET", "/exchange/scope")
        assert code == 403 and denied_scope["error"] == "device_revoked"
        code, denied_snap = _mobile_call(
            server2_safe, mobile, "GET", "/exchange/expense-snapshot", grant_version=gv2
        )
        assert code == 403 and denied_snap["error"] == "device_revoked"

        # Editing Copy 2's mobile expense after revoke updates ONLY Copy 2 (+undeliverable outbox),
        # leaving both Source DB (121.35) and Copy 1 (110.35) completely untouched.
        _normal_app_edit_expense_amount(
            copy2_db,
            branch_id=main_branch_id,
            expense_id="exp-b-copy2-mobile-1",
            new_amount="12.00",
        )
        copy2_after_revoke = _inspect_ledger(copy2_db, main_branch_id)
        assert copy2_after_revoke["total_cents"] == 12135 + 1200  # 13335
        assert [row["delivery_state"] for row in copy2_after_revoke["outbound"]] == ["unsent"]

        source_final = _inspect_ledger(source_db, main_branch_id)
        assert source_final["total_cents"] == 12135
        assert source_final["receipts"] == []
        assert source_final["outbound"] == []
        assert _inspect_ledger(copy1_db, main_branch_id)["total_cents"] == 11035
        assert [
            row["delivery_state"] for row in _inspect_ledger(copy1_db, main_branch_id)["outbound"]
        ] == ["confirmed", "unsent"]
    finally:
        server2_safe.stop()
