"""End-to-end HTTPS tests for Roadmap Item 9: persistent source-DB sync identity.

Verifies on temporary normal-application SQLite databases created via real FastAPI routes:
1. Unenabled normal-app DB continues to be rejected (both default isolated mode and
   internal source-sync mode), while existing isolated handoff DBs remain untouched.
2. Explicit enablement (`enable_source_sync`) persists a stable dataset_id across repeat
   enablement and server restarts while keeping `validate_handoff_database` rejecting it.
3. Paired device authorized on `(ds_source, trip_1, main_branch)` can sync ONLY that
   selected branch and cannot write/read/leak `fork_branch` or `trip_2`.
4. D1 backup/restore (`desktop.backup`) produces a copy immediately distinguished as
   `restored_copy` and rejected before explicit confirmation; explicitly enabling the copy
   mints a brand-new `ds_copy != ds_source`.
5. Old device holding an active grant for `ds_source` in the same pairing `state_dir` is
   rejected (`403 exchange_not_authorized`) across ALL 7 LAN exchange endpoints on the
   restored copy (both v2 with `X-Exchange-Grant-Version` and legacy v1 without it), with
   zero ledger/outbox changes and zero trip/branch title leakage, while still reconnecting
   cleanly when pointed back at the original source DB.
6. Reuses `desktop.runtime.check_database_owner` so matching `application` ownership succeeds
   and foreign/QA ownership is rejected.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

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

from backend.scripts.handoff_database import validate_handoff_database  # noqa: E402
from desktop import backup as d1_backup  # noqa: E402
from desktop import runtime as desktop_runtime  # noqa: E402
from desktop.lan_pairing import (  # noqa: E402
    SCOPE_VERSION_V2,
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)
from desktop.sync_database import (  # noqa: E402
    enable_source_sync,
    inspect_sync_database,
    list_sync_targets,
    sync_identity_sidecar_path,
    validate_sync_target,
)

HANDOFF_SCRIPT = REPO_ROOT / "backend" / "scripts" / "exchange_trip_handoff.py"


@asynccontextmanager
async def _open_normal_app_client(db_path: Path):
    """Open real FastAPI routers against an explicit temporary SQLite DB (no .env)."""
    conn = await create_connection(db_path)
    settings = Settings(_env_file=None, amap_api_key=None)
    async with open_checkpointer(db_path) as checkpointer:
        graph = build_graph(FakeLLM(), FakeSearch(), settings=settings, checkpointer=checkpointer)
        app = FastAPI()
        app.state.store = SessionStore(conn)
        app.state.graph = graph
        app.dependency_overrides[get_settings] = lambda: settings
        register_exception_handlers(app)
        for router in (routes_session, routes_chat, routes_itinerary, routes_export, routes_system):
            app.include_router(router.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://normal-app.local",
        ) as client:
            yield client, app.state.store
    await conn.close()


def _create_multi_trip_normal_app_db(db_path: Path) -> dict[str, Any]:
    """Create 2 fictional trips (Trip 1 with primary + forked branch, Trip 2 with primary)."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            # Trip 1: 虚构苏州三日游 (main branch + forked branch)
            s1 = (await client.post("/api/sessions", json={"title": "虚构苏州三日游"})).json()
            t1_id = s1["session"]["id"]
            t1_main_bid = s1["branches"][0]["id"]
            t1_v1 = (
                await client.post(
                    "/api/chat",
                    json={
                        "message": "虚构苏州三日游",
                        "session_id": t1_id,
                        "branch_id": t1_main_bid,
                    },
                )
            ).json()["version_id"]

            fork_resp = await client.post(
                f"/api/sessions/{t1_id}/branches",
                json={
                    "title": "虚构园林备选",
                    "parent_branch_id": t1_main_bid,
                    "fork_version_id": t1_v1,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            t1_fork_bid = next(b["id"] for b in fork_resp.json()["items"] if b["id"] != t1_main_bid)
            t1_fork_head = (await client.get(f"/api/branches/{t1_fork_bid}/versions")).json()[
                "items"
            ][-1]["id"]

            t1_exp = await client.post(
                f"/api/versions/{t1_v1}/expenses",
                json={
                    "title": "虚构评弹茶座",
                    "amount": "86.35",
                    "category": "meal",
                    "request_id": "t1-main-init-exp",
                },
            )
            assert t1_exp.status_code == 200, t1_exp.text
            t1_main_head = t1_exp.json()["version"]["id"]

            # Trip 2: 虚构南京两日游 (completely separate trip)
            s2 = (await client.post("/api/sessions", json={"title": "虚构南京两日游"})).json()
            t2_id = s2["session"]["id"]
            t2_main_bid = s2["branches"][0]["id"]
            t2_v1 = (
                await client.post(
                    "/api/chat",
                    json={
                        "message": "虚构南京两日游",
                        "session_id": t2_id,
                        "branch_id": t2_main_bid,
                    },
                )
            ).json()["version_id"]
            t2_exp = await client.post(
                f"/api/versions/{t2_v1}/expenses",
                json={
                    "title": "虚构玄武湖船票",
                    "amount": "55.00",
                    "category": "ticket",
                    "request_id": "t2-main-init-exp",
                },
            )
            assert t2_exp.status_code == 200, t2_exp.text
            t2_main_head = t2_exp.json()["version"]["id"]

            return {
                "trip1": {
                    "travel_id": t1_id,
                    "title": "虚构苏州三日游",
                    "main_branch_id": t1_main_bid,
                    "main_head_id": t1_main_head,
                    "fork_branch_id": t1_fork_bid,
                    "fork_head_id": t1_fork_head,
                },
                "trip2": {
                    "travel_id": t2_id,
                    "title": "虚构南京两日游",
                    "main_branch_id": t2_main_bid,
                    "main_head_id": t2_main_head,
                },
            }

    return asyncio.run(_run())


def _normal_app_edit_expense_amount(
    db_path: Path, *, branch_id: str, expense_id: str, new_amount: str
) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as (client, _store):
            head_id = (await client.get(f"/api/branches/{branch_id}/versions")).json()["items"][-1][
                "id"
            ]
            detail = (await client.get(f"/api/versions/{head_id}")).json()
            target = next(e for e in detail["itinerary"]["expenses"] if e["id"] == expense_id)
            resp = await client.put(
                f"/api/versions/{head_id}/expenses/{expense_id}",
                json={
                    "title": target["title"],
                    "amount": new_amount,
                    "category": target["category"],
                    "day": target.get("day"),
                    "activity_id": target.get("activity_id"),
                    "notes": target.get("notes") or "",
                    "receipt_ids": target.get("receipt_ids") or [],
                    "budget_item_id": target.get("budget_item_id"),
                    "settles_budget": bool(target.get("settles_budget", False)),
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    return asyncio.run(_run())


def _inspect_ledger(db_path: Path, branch_id: str) -> dict[str, Any]:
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
        expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
        outbound = [
            dict(r)
            for r in db.execute(
                "SELECT operation_id, delivery_state FROM exchange_outbound_operations "
                "WHERE branch_id = ? ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        return {
            "head_revision_id": str(head["id"]),
            "total_cents": sum(int(e["amount_cents"]) for e in expenses),
            "expense_ids": [str(e["id"]) for e in expenses],
            "outbound": outbound,
        }


def _control_call(
    state_dir: Path, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    info = json.loads((state_dir / "control.json").read_text(encoding="utf-8"))
    conn = http.client.HTTPConnection(info["control_host"], info["control_port"], timeout=10.0)
    headers = {"X-Control-Token": info["control_token"]}
    payload: bytes | None = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read(256 * 1024).decode("utf-8"))
    finally:
        conn.close()


def _pair_and_authorize(
    server: ForegroundPairingServer,
    *,
    state_dir: Path,
    device_id: str,
    source_device_id: str,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
) -> dict[str, Any]:
    code, opened = _control_call(state_dir, "POST", "/control/pairing/open", {"ttl_seconds": 120})
    assert code == 200 and opened["ok"] is True
    sess = opened["pairing_session"]
    nonce = "c" * 32
    code, req = pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method="POST",
        path="/pair/request",
        body={
            "pairing_session_id": sess["pairing_session_id"],
            "pairing_code": sess["pairing_code"],
            "device_id": device_id,
            "device_name": "Source Sync Phone",
            "client_nonce": nonce,
        },
    )
    assert code == 200 and req["ok"] is True
    sas = compute_sas_code(
        pairing_code=sess["pairing_code"],
        cert_sha256=server.cert_sha256,
        pairing_session_id=sess["pairing_session_id"],
        device_id=device_id,
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    code, approved = _control_call(
        state_dir,
        "POST",
        "/control/pairing/approve",
        {"request_id": req["request_id"], "sas_code": sas},
    )
    assert code == 200 and approved["ok"] is True
    code, done = pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method="POST",
        path="/pair/complete",
        body={
            "request_id": req["request_id"],
            "device_id": device_id,
            "client_nonce": nonce,
            "sas_code": sas,
        },
    )
    assert code == 200 and done["ok"] is True
    code, bound = _control_call(
        state_dir,
        "POST",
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
        "token": str(done["device_token"]),
        "grant_version": str(bound["grant"]["grant_version"]),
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
    headers = {
        "Authorization": f"Bearer {mobile['token']}",
        "X-Device-Id": mobile["device_id"],
    }
    if include_scope_v2:
        headers["X-Exchange-Scope-Version"] = SCOPE_VERSION_V2
    if grant_version is not None:
        headers["X-Exchange-Grant-Version"] = grant_version
    return pinned_https_request(
        host=server.bind_host,
        port=server.lan_port,
        expected_cert_sha256=server.cert_sha256,
        method=method,
        path=path,
        body=body,
        headers=headers,
    )


def _expense_create_cmd(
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
            "category": "meal",
            "day": None,
            "activity_id": None,
            "notes": "源库同步验证",
            "receipt_ids": [],
            "allow_shared_receipts": False,
            "budget_item_id": None,
            "settles_budget": False,
        },
    }


def _receipt_lookup_cmd(
    *, dataset_id: str, source_device_id: str, operation_id: str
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


def _confirm_body(item: dict[str, Any], *, mobile_rev: str) -> dict[str, Any]:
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


# ---------------------------------------------------------------------------
# 1. Unenabled DB rejection & isolated handoff DB preservation
# ---------------------------------------------------------------------------


def test_unenabled_and_handoff_isolation_boundaries(tmp_path: Path):
    """Unenabled normal-app DBs stay rejected; existing isolated handoff DBs still work."""
    source_db = tmp_path / "unenabled" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    _create_multi_trip_normal_app_db(source_db)

    # Default mode (isolated-only) rejects unenabled normal-app DB.
    with pytest.raises(ValueError, match="invalid_handoff_database"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-default",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
        )

    # Source-sync mode ALSO rejects unenabled normal-app DB until explicitly enabled.
    with pytest.raises(ValueError, match="sync_not_enabled"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-source",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=True,
        )

    # Existing isolated handoff DB initialized via init-trip still works with default mode!
    handoff_dir = tmp_path / "handoff-work"
    proc = subprocess.run(
        [sys.executable, str(HANDOFF_SCRIPT), "init-trip", "--work-dir", str(handoff_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    ctx = json.loads(proc.stdout)
    handoff_db = Path(ctx["database"])
    handoff_state = tmp_path / "handoff-state"
    srv = ForegroundPairingServer(
        state_dir=handoff_state,
        bind_host="127.0.0.1",
        port=0,
        trip_db=handoff_db,
        allow_source_sync=False,
    )
    srv.start()
    try:
        code, stat = _control_call(handoff_state, "GET", "/control/status")
        assert code == 200 and stat["ok"] is True
        assert stat["database_kind"] == "handoff"
        assert stat["dataset_id"] == ctx["dataset_id"]

        mobile = _pair_and_authorize(
            srv,
            state_dir=handoff_state,
            device_id="handoff-phone",
            source_device_id="handoff-mobile-1",
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
        )
        code, sc = _mobile_call(srv, mobile, "GET", "/exchange/scope")
        assert code == 200 and sc["scope"]["dataset_id"] == ctx["dataset_id"]
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# 2. Explicit enable, reopen, branch isolation & D1 restored-copy rejection
# ---------------------------------------------------------------------------


def test_source_sync_enable_reopen_branch_isolation_and_d1_copy_rejection(tmp_path: Path):
    """End-to-end verification of Roadmap Item 9 across source DB, branches, and D1 copy."""
    source_db = tmp_path / "source-app" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    state_dir = tmp_path / "shared-pairing-state"

    data = _create_multi_trip_normal_app_db(source_db)
    t1 = data["trip1"]
    t2 = data["trip2"]

    # 1. Explicit enable on normal-app DB persists dataset_id; repeat enable keeps exact ID.
    enabled1 = enable_source_sync(source_db)
    assert enabled1["status"] == "enabled" and enabled1["kind"] == "source"
    assert enabled1["created"] is True and enabled1["reused"] is False
    ds_source = enabled1["dataset_id"]

    enabled2 = enable_source_sync(source_db)
    assert enabled2["created"] is False and enabled2["reused"] is True
    assert enabled2["dataset_id"] == ds_source

    # Handoff-only gate MUST still reject the enabled normal-app DB!
    with pytest.raises(ValueError, match="invalid_handoff_database"):
        validate_handoff_database(source_db)
    with pytest.raises(ValueError, match="invalid_handoff_database"):
        ForegroundPairingServer(
            state_dir=tmp_path / "reject-default-mode",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=False,
        )

    # Target discovery finds both trips and both branches of Trip 1.
    targets = list_sync_targets(source_db, allow_source=True)
    assert targets["dataset_id"] == ds_source
    assert {trip["travel_id"] for trip in targets["trips"]} == {t1["travel_id"], t2["travel_id"]}
    selected_target = validate_sync_target(
        source_db,
        travel_id=t1["travel_id"],
        branch_id=t1["main_branch_id"],
        allow_source=True,
    )
    assert selected_target["branch_id"] == t1["main_branch_id"]

    # 2. Start ForegroundPairingServer on enabled source DB & authorize Trip 1 main branch ONLY.
    srv1 = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv1.start()
    try:
        code, stat = _control_call(state_dir, "GET", "/control/status")
        assert code == 200 and stat["dataset_id"] == ds_source and stat["database_kind"] == "source"

        mobile = _pair_and_authorize(
            srv1,
            state_dir=state_dir,
            device_id="paired-source-phone",
            source_device_id="source-mobile-1",
            dataset_id=ds_source,
            travel_id=t1["travel_id"],
            branch_id=t1["main_branch_id"],
        )
        gv1 = mobile["grant_version"]

        # Authorized branch write succeeds on source_db.
        code, created = _mobile_call(
            srv1,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_cmd(
                dataset_id=ds_source,
                source_device_id=mobile["source_device_id"],
                operation_id="op-src-1",
                travel_id=t1["travel_id"],
                branch_id=t1["main_branch_id"],
                entity_id="exp-src-1",
                expected_revision_id=t1["main_head_id"],
                title="平江路苏式面",
                amount_cents=1723,
            ),
        )
        assert code == 200 and created["ok"] is True
        rev_after_mobile = created["receipt"]["result_revision_id"]
        assert _inspect_ledger(source_db, t1["main_branch_id"])["total_cents"] == 8635 + 1723

        # Cross-branch write (Trip 1 forked branch) is strictly rejected -> 403 unauthorized.
        code, cross_br = _mobile_call(
            srv1,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_cmd(
                dataset_id=ds_source,
                source_device_id=mobile["source_device_id"],
                operation_id="op-src-wrong-branch",
                travel_id=t1["travel_id"],
                branch_id=t1["fork_branch_id"],
                entity_id="exp-wrong-branch",
                expected_revision_id=t1["fork_head_id"],
                title="误投备选分支",
                amount_cents=999,
            ),
        )
        assert code == 403 and cross_br["error"] == "unauthorized"
        assert _inspect_ledger(source_db, t1["fork_branch_id"])["total_cents"] == 0

        # Cross-trip write (Trip 2) is strictly rejected -> 403 unauthorized.
        code, cross_trip = _mobile_call(
            srv1,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_cmd(
                dataset_id=ds_source,
                source_device_id=mobile["source_device_id"],
                operation_id="op-src-wrong-trip",
                travel_id=t2["travel_id"],
                branch_id=t2["main_branch_id"],
                entity_id="exp-wrong-trip",
                expected_revision_id=t2["main_head_id"],
                title="误投南京旅行",
                amount_cents=888,
            ),
        )
        assert code == 403 and cross_trip["error"] == "unauthorized"
        assert _inspect_ledger(source_db, t2["main_branch_id"])["total_cents"] == 5500

        # Desktop edits the mobile expense amount on source_db -> outbox enqueued, mobile confirms.
        _normal_app_edit_expense_amount(
            source_db,
            branch_id=t1["main_branch_id"],
            expense_id="exp-src-1",
            new_amount="21.50",
        )
        code, pulled = _mobile_call(
            srv1, mobile, "POST", "/exchange/expense-patch/pull", grant_version=gv1, body={}
        )
        assert code == 200 and len(pulled["items"]) == 1
        code, confirmed = _mobile_call(
            srv1,
            mobile,
            "POST",
            "/exchange/expense-patch/confirm",
            grant_version=gv1,
            body=_confirm_body(pulled["items"][0], mobile_rev="m-rev-src-2"),
        )
        assert code == 200 and confirmed["confirmed"] is True

        # Queue a second unsent outbound patch so we can verify restored copy never advances it!
        _normal_app_edit_expense_amount(
            source_db,
            branch_id=t1["main_branch_id"],
            expense_id="exp-src-1",
            new_amount="23.00",
        )
        assert _inspect_ledger(source_db, t1["main_branch_id"])["total_cents"] == 8635 + 2300
    finally:
        srv1.stop()

    # 3. Reopen / restart server on the SAME source_db -> identity persists, phone reconnects!
    srv2 = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv2.start()
    try:
        code, sc = _mobile_call(srv2, mobile, "GET", "/exchange/scope")
        assert code == 200 and sc["scope"]["dataset_id"] == ds_source
        assert sc["scope"]["travel_id"] == t1["travel_id"]
        assert sc["scope"]["branch_id"] == t1["main_branch_id"]

        code, rec = _mobile_call(
            srv2,
            mobile,
            "POST",
            "/exchange/receipt-lookup",
            grant_version=gv1,
            body=_receipt_lookup_cmd(
                dataset_id=ds_source,
                source_device_id=mobile["source_device_id"],
                operation_id="op-src-1",
            ),
        )
        assert code == 200 and rec["state"] == "committed"
        assert rec["receipt"]["result_revision_id"] == rev_after_mobile

        code, snap = _mobile_call(
            srv2, mobile, "GET", "/exchange/expense-snapshot", grant_version=gv1
        )
        assert code == 200 and sum(e["amount_cents"] for e in snap["snapshot"]["expenses"]) == 10935
    finally:
        srv2.stop()

    # 4. D1 backup + restore of the enabled source_db -> distinguishable & rejected before enable!
    backup_pkg = tmp_path / "d1-backup-pkg"
    d1_backup.create_backup(source_db, backup_pkg)
    copy_db = Path(d1_backup.restore_backup(backup_pkg, tmp_path / "d1-restored-copy")["path"])

    copy_inspect = inspect_sync_database(copy_db)
    assert copy_inspect["status"] == "restored_copy"
    assert copy_inspect["enabled"] is False
    assert copy_inspect["copied_from_dataset_id"] == ds_source

    # Server refuses to open the unenabled D1 restored copy.
    with pytest.raises(ValueError, match="sync_restored_copy_not_enabled"):
        ForegroundPairingServer(
            state_dir=state_dir,
            bind_host="127.0.0.1",
            port=0,
            trip_db=copy_db,
            allow_source_sync=True,
        )

    # Default enable refuses without explicit confirmation; explicit enable mints new ds_copy.
    with pytest.raises(ValueError, match="sync_restored_copy_requires_explicit_confirm"):
        enable_source_sync(copy_db)
    copy_enabled = enable_source_sync(copy_db, allow_restored_copy=True)
    ds_copy = copy_enabled["dataset_id"]
    assert copy_enabled["kind"] == "restored_copy"
    assert ds_copy != ds_source
    assert copy_enabled["copied_from_dataset_id"] == ds_source
    assert enable_source_sync(copy_db)["dataset_id"] == ds_copy

    # 5. Start server on the enabled D1 restored copy using the SAME state_dir (ds_source grant).
    #    Old device MUST be rejected across ALL 7 LAN exchange endpoints with zero leakage/mutation!
    copy_ledger_before = _inspect_ledger(copy_db, t1["main_branch_id"])
    srv_copy = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=copy_db,
        allow_source_sync=True,
    )
    srv_copy.start()
    try:
        code, stat_c = _control_call(state_dir, "GET", "/control/status")
        assert (
            code == 200
            and stat_c["dataset_id"] == ds_copy
            and stat_c["database_kind"] == "restored_copy"
        )

        # Control plane refuses binding old ds_source against ds_copy server.
        code, bad_bind = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": mobile["device_id"],
                "dataset_id": ds_source,
                "source_device_id": mobile["source_device_id"],
                "travel_id": t1["travel_id"],
                "branch_id": t1["main_branch_id"],
            },
        )
        assert code == 400 and bad_bind["error"] == "invalid_grant"

        # Check ALL 7 LAN endpoints (both v2 with grant_version AND legacy v1 without it).
        probe_requests: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", "/exchange/scope", None),
            ("GET", "/exchange/expense-snapshot", None),
            ("GET", "/exchange/itinerary-snapshot", None),
            (
                "POST",
                "/exchange/expense-create",
                _expense_create_cmd(
                    dataset_id=ds_source,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-old-grant-on-copy-1",
                    travel_id=t1["travel_id"],
                    branch_id=t1["main_branch_id"],
                    entity_id="exp-old-grant-on-copy-1",
                    expected_revision_id=copy_ledger_before["head_revision_id"],
                    title="旧授权写副本",
                    amount_cents=500,
                ),
            ),
            (
                "POST",
                "/exchange/expense-create",
                _expense_create_cmd(
                    dataset_id=ds_copy,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-forged-ds-on-copy-2",
                    travel_id=t1["travel_id"],
                    branch_id=t1["main_branch_id"],
                    entity_id="exp-forged-ds-on-copy-2",
                    expected_revision_id=copy_ledger_before["head_revision_id"],
                    title="伪造新数据集写副本",
                    amount_cents=600,
                ),
            ),
            (
                "POST",
                "/exchange/receipt-lookup",
                _receipt_lookup_cmd(
                    dataset_id=ds_source,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-src-1",
                ),
            ),
            ("POST", "/exchange/expense-patch/pull", {}),
            (
                "POST",
                "/exchange/expense-patch/confirm",
                {
                    "ok": True,
                    "state": "committed",
                    "receipt": {
                        "operation": {
                            "dataset_id": ds_source,
                            "source_device_id": "desktop-device-1",
                            "operation_id": "fake-op-id",
                        }
                    },
                },
            ),
        ]

        for include_v2 in (True, False):
            for method, path, body in probe_requests:
                gv_hdr = gv1 if (include_v2 and path != "/exchange/scope") else None
                code, resp = _mobile_call(
                    srv_copy,
                    mobile,
                    method,
                    path,
                    body=body,
                    grant_version=gv_hdr,
                    include_scope_v2=include_v2,
                )
                assert code == 403 and resp == {"ok": False, "error": "exchange_not_authorized"}, (
                    include_v2,
                    path,
                    code,
                    resp,
                )
                # Ensure zero trip/branch/dataset info is leaked in error response.
                raw_resp = json.dumps(resp, ensure_ascii=False)
                assert t1["title"] not in raw_resp
                assert t2["title"] not in raw_resp
                assert ds_copy not in raw_resp

        # Restored copy ledger and unsent outbox queue remained 100% untouched!
        assert _inspect_ledger(copy_db, t1["main_branch_id"]) == copy_ledger_before
    finally:
        srv_copy.stop()

    # 6. Switching server back to original source_db: old device STILL works seamlessly!
    srv_back = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv_back.start()
    try:
        code, sc_back = _mobile_call(srv_back, mobile, "GET", "/exchange/scope")
        assert code == 200 and sc_back["scope"]["dataset_id"] == ds_source
        assert sc_back["scope"]["grant_version"] == gv1
        code, pull_back = _mobile_call(
            srv_back, mobile, "POST", "/exchange/expense-patch/pull", grant_version=gv1, body={}
        )
        assert code == 200 and len(pull_back["items"]) == 1
    finally:
        srv_back.stop()


# ---------------------------------------------------------------------------
# 3. Runtime ownership record reuse
# ---------------------------------------------------------------------------


def test_owner_metadata_enforced_for_source_sync_server(tmp_path: Path):
    """Matching `application` owner succeeds; QA/foreign owner fails closed."""
    source_db = tmp_path / "owned-app" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    _create_multi_trip_normal_app_db(source_db)

    app_selection = {
        "profile": "application",
        "mode": desktop_runtime.mode(),
        "project": str(REPO_ROOT),
        "backend_cwd": str(REPO_ROOT / "backend"),
        "database": str(source_db.resolve()),
    }
    with desktop_runtime.database_lock(app_selection):
        pass

    enabled = enable_source_sync(source_db)
    srv = ForegroundPairingServer(
        state_dir=tmp_path / "state-owned",
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv.start()
    try:
        assert srv.exchange_bridge is not None
        assert srv.exchange_bridge.dataset_id == enabled["dataset_id"]
    finally:
        srv.stop()

    # Flipping owner record to foreign mode / QA profile blocks starting sync server.
    owner_file = source_db.with_name(source_db.name + ".travelflow-owner.json")
    owner_file.write_text(
        json.dumps({**app_selection, "profile": "application-qa"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sync_owner_mismatch"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-foreign",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=True,
        )


# ---------------------------------------------------------------------------
# 4. Crash-recovery retry vs post-active sidecar loss on ForegroundPairingServer
# ---------------------------------------------------------------------------


def test_source_sync_retry_after_first_enable_failure_and_post_active_sidecar_loss(tmp_path: Path):
    """Failed first enable blocks server until retried; post-active sidecar loss rejects access."""
    source_db = tmp_path / "retry-e2e" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    _create_multi_trip_normal_app_db(source_db)

    with (
        patch("desktop.sync_database.os.replace", side_effect=OSError("simulated io error")),
        pytest.raises(OSError),
    ):
        enable_source_sync(source_db)

    with pytest.raises(ValueError, match="sync_not_enabled"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-incomplete",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=True,
        )

    enabled = enable_source_sync(source_db)
    srv = ForegroundPairingServer(
        state_dir=tmp_path / "state-active",
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv.start()
    try:
        assert srv.exchange_bridge is not None
        assert srv.exchange_bridge.dataset_id == enabled["dataset_id"]
    finally:
        srv.stop()

    # After successful activation, losing the sidecar MUST reject both server startup and retry.
    sync_identity_sidecar_path(source_db).unlink()
    with pytest.raises(ValueError, match="sync_identity_mismatch"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-lost-sidecar",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=True,
        )
    with pytest.raises(ValueError, match="sync_identity_mismatch"):
        enable_source_sync(source_db)


# ---------------------------------------------------------------------------
# 5. Non-ASCII dataset_id handling on control plane & business endpoints
# ---------------------------------------------------------------------------


def test_non_ascii_dataset_id_control_and_business_responses(tmp_path: Path):
    """Non-ASCII dataset_ids return clean 400/403/200 JSON responses without TypeError crashes."""
    # Part A: ASCII source DB receiving non-ASCII dataset_id on control & business planes.
    source_db = tmp_path / "non-ascii-src" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    state_dir = tmp_path / "non-ascii-state"
    trips = _create_multi_trip_normal_app_db(source_db)
    t1 = trips["trip1"]
    enabled = enable_source_sync(source_db)
    ds_ascii = enabled["dataset_id"]

    srv = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv.start()
    try:
        mobile = _pair_and_authorize(
            srv,
            state_dir=state_dir,
            device_id="phone-non-ascii",
            source_device_id="mobile-non-ascii",
            dataset_id=ds_ascii,
            travel_id=t1["travel_id"],
            branch_id=t1["main_branch_id"],
        )
        gv1 = mobile["grant_version"]

        # Control plane: mismatched non-ASCII dataset_id returns clean 400 invalid_grant.
        code, ctrl_resp = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": mobile["device_id"],
                "dataset_id": "数据集-中文-不匹配",
                "source_device_id": mobile["source_device_id"],
                "travel_id": t1["travel_id"],
                "branch_id": t1["main_branch_id"],
            },
        )
        assert code == 400 and ctrl_resp == {"ok": False, "error": "invalid_grant"}

        # Business plane: simulate an existing grant holding a non-ASCII dataset_id in pairing DB
        # and verify ALL 7 LAN endpoints return clean 403 exchange_not_authorized (no TypeError!).
        with closing(sqlite3.connect(state_dir / "pairing.sqlite")) as pdb:
            pdb.execute(
                "UPDATE device_exchange_grants SET dataset_id = ? WHERE paired_device_id = ?",
                ("数据集-旧授权-中文", mobile["device_id"]),
            )
            pdb.commit()

        probes: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", "/exchange/scope", None),
            ("GET", "/exchange/expense-snapshot", None),
            ("GET", "/exchange/itinerary-snapshot", None),
            (
                "POST",
                "/exchange/expense-create",
                _expense_create_cmd(
                    dataset_id="数据集-旧授权-中文",
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-non-ascii-1",
                    travel_id=t1["travel_id"],
                    branch_id=t1["main_branch_id"],
                    entity_id="exp-non-ascii-1",
                    expected_revision_id=t1["main_head_id"],
                    title="非ASCII数据集测试",
                    amount_cents=1200,
                ),
            ),
            (
                "POST",
                "/exchange/receipt-lookup",
                _receipt_lookup_cmd(
                    dataset_id="数据集-旧授权-中文",
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-non-ascii-1",
                ),
            ),
            ("POST", "/exchange/expense-patch/pull", {}),
            (
                "POST",
                "/exchange/expense-patch/confirm",
                {
                    "ok": True,
                    "state": "committed",
                    "receipt": {
                        "operation": {
                            "dataset_id": "数据集-旧授权-中文",
                            "source_device_id": "desktop-device-1",
                            "operation_id": "op-patch-non-ascii",
                        }
                    },
                },
            ),
        ]
        for method, path, body in probes:
            gv_hdr = gv1 if path != "/exchange/scope" else None
            code, resp = _mobile_call(
                srv, mobile, method, path, body=body, grant_version=gv_hdr, include_scope_v2=True
            )
            assert code == 403 and resp == {"ok": False, "error": "exchange_not_authorized"}, (
                path,
                code,
                resp,
            )
    finally:
        srv.stop()

    # Part B: Non-ASCII active database dataset_id (matching & mismatching on control + business).
    non_ascii_ds = "数据集-杭州-中文-1"
    handoff_dir = tmp_path / "handoff-non-ascii"
    proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "init-trip",
            "--work-dir",
            str(handoff_dir),
            "--dataset-id",
            non_ascii_ds,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    ctx = json.loads(proc.stdout)
    h_state = tmp_path / "handoff-non-ascii-state"
    srv_h = ForegroundPairingServer(
        state_dir=h_state,
        bind_host="127.0.0.1",
        port=0,
        trip_db=Path(ctx["database"]),
    )
    srv_h.start()
    try:
        mobile_h = _pair_and_authorize(
            srv_h,
            state_dir=h_state,
            device_id="phone-non-ascii-h",
            source_device_id="mobile-non-ascii-h",
            dataset_id=non_ascii_ds,
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
        )

        # Control mismatch with both ASCII and another non-ASCII dataset_id returns clean 400.
        for wrong_ds in ("ascii-wrong-ds", "数据集-北京-错误"):
            code, bad = _control_call(
                h_state,
                "POST",
                "/control/devices/bind-exchange",
                {
                    "device_id": mobile_h["device_id"],
                    "dataset_id": wrong_ds,
                    "source_device_id": mobile_h["source_device_id"],
                    "travel_id": ctx["travel_id"],
                    "branch_id": ctx["branch_id"],
                },
            )
            assert code == 400 and bad == {"ok": False, "error": "invalid_grant"}

        # Matching non-ASCII dataset_id works cleanly on business endpoints!
        code, sc = _mobile_call(srv_h, mobile_h, "GET", "/exchange/scope")
        assert code == 200 and sc["scope"]["dataset_id"] == non_ascii_ds
        code, snap = _mobile_call(
            srv_h,
            mobile_h,
            "GET",
            "/exchange/expense-snapshot",
            grant_version=mobile_h["grant_version"],
        )
        assert code == 200 and snap["snapshot"]["dataset_id"] == non_ascii_ds
    finally:
        srv_h.stop()
