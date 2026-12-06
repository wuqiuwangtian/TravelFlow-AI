"""End-to-end tests for Roadmap Item 11: verified D1 pre-enable backup & restore isolation.

Verifies on temporary fictional trips created through real normal-application FastAPI routes:
1. If D1 pre-enable backup fails or is incomplete, the database stays strictly unenabled and
   `ForegroundPairingServer(..., allow_source_sync=True)` refuses to open it.
2. First `enable_source_sync()` creates & verifies a locatable D1 backup BEFORE mutating the
   database; repeat enablement preserves both `dataset_id` and backup bytes without overwriting.
3. After subsequent mobile writes, desktop amount edits, confirmed & unsent outbound patches,
   and new desktop expenses on the original source DB, restoring the pre-enable backup to a
   fresh independent directory via `desktop.backup.restore_backup()` yields:
   - Exact pre-enable trips, branches, versions, and ledger totals via real normal-app APIs.
   - Original source DB ledger, receipts, outbound queue, and dataset identity 100% unaffected.
   - Old paired mobile device CANNOT access the restored copy (rejected before enable with
     `sync_not_enabled`, and even after explicit enable rejected with `403 exchange_not_authorized`
     across all 7 LAN exchange endpoints while still able to reconnect to the original source DB).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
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

from desktop import backup as d1_backup  # noqa: E402
from desktop.lan_pairing import (  # noqa: E402
    SCOPE_VERSION_V2,
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)
from desktop.sync_database import enable_source_sync, inspect_sync_database  # noqa: E402


@asynccontextmanager
async def _open_normal_app_client(db_path: Path):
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
            yield client
    await conn.close()


def _create_fictional_multi_trip_db(db_path: Path) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            # Trip 1: 虚构苏州三日游 (main 86.35 + forked branch 0.00)
            s1 = (await client.post("/api/sessions", json={"title": "虚构苏州三日游"})).json()
            t1_id = s1["session"]["id"]
            t1_main = s1["branches"][0]["id"]
            t1_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "虚构苏州三日游", "session_id": t1_id, "branch_id": t1_main},
                )
            ).json()["version_id"]
            fork_resp = await client.post(
                f"/api/sessions/{t1_id}/branches",
                json={
                    "title": "虚构园林备选",
                    "parent_branch_id": t1_main,
                    "fork_version_id": t1_v1,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            t1_fork = next(b["id"] for b in fork_resp.json()["items"] if b["id"] != t1_main)
            t1_fork_v1 = (await client.get(f"/api/branches/{t1_fork}/versions")).json()["items"][
                -1
            ]["id"]
            t1_exp = await client.post(
                f"/api/versions/{t1_v1}/expenses",
                json={
                    "title": "虚构评弹茶座",
                    "amount": "86.35",
                    "category": "meal",
                    "request_id": "pre-backup-t1-init",
                },
            )
            assert t1_exp.status_code == 200, t1_exp.text
            t1_head = t1_exp.json()["version"]["id"]

            # Trip 2: 虚构南京两日游 (main 55.00)
            s2 = (await client.post("/api/sessions", json={"title": "虚构南京两日游"})).json()
            t2_id = s2["session"]["id"]
            t2_main = s2["branches"][0]["id"]
            t2_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "虚构南京两日游", "session_id": t2_id, "branch_id": t2_main},
                )
            ).json()["version_id"]
            t2_exp = await client.post(
                f"/api/versions/{t2_v1}/expenses",
                json={
                    "title": "虚构玄武湖船票",
                    "amount": "55.00",
                    "category": "ticket",
                    "request_id": "pre-backup-t2-init",
                },
            )
            assert t2_exp.status_code == 200, t2_exp.text
            t2_head = t2_exp.json()["version"]["id"]

            return {
                "trip1": {
                    "travel_id": t1_id,
                    "title": "虚构苏州三日游",
                    "main_branch_id": t1_main,
                    "main_versions": [t1_v1, t1_head],
                    "main_head_id": t1_head,
                    "fork_branch_id": t1_fork,
                    "fork_versions": [t1_fork_v1],
                },
                "trip2": {
                    "travel_id": t2_id,
                    "title": "虚构南京两日游",
                    "main_branch_id": t2_main,
                    "main_versions": [t2_v1, t2_head],
                    "main_head_id": t2_head,
                },
            }

    return asyncio.run(_run())


def _read_normal_app_snapshot(db_path: Path) -> dict[str, Any]:
    """Read trips, branches, version IDs, and expenses through real normal-app FastAPI routes."""

    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            sessions = (await client.get("/api/sessions")).json()["items"]
            trips: dict[str, Any] = {}
            for s in sessions:
                sid = s["id"]
                detail = (await client.get(f"/api/sessions/{sid}")).json()
                branches: dict[str, Any] = {}
                for b in detail["branches"]:
                    bid = b["id"]
                    vers = [v["id"] for v in detail["versions"][bid]]
                    head_detail = (await client.get(f"/api/versions/{vers[-1]}")).json()
                    expenses = [
                        {
                            "id": e["id"],
                            "title": e["title"],
                            "amount_cents": int(e["amount_cents"]),
                        }
                        for e in head_detail["itinerary"]["expenses"]
                    ]
                    branches[bid] = {
                        "title": b["title"],
                        "versions": vers,
                        "expenses": expenses,
                        "total_cents": sum(e["amount_cents"] for e in expenses),
                    }
                trips[sid] = {"title": s["title"], "branches": branches}
            return trips

    return asyncio.run(_run())


def _normal_app_add_expense(
    db_path: Path, *, branch_id: str, title: str, amount: str, request_id: str
) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            head_id = (await client.get(f"/api/branches/{branch_id}/versions")).json()["items"][-1][
                "id"
            ]
            resp = await client.post(
                f"/api/versions/{head_id}/expenses",
                json={
                    "title": title,
                    "amount": amount,
                    "category": "ticket",
                    "request_id": request_id,
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    return asyncio.run(_run())


def _normal_app_edit_expense_amount(
    db_path: Path, *, branch_id: str, expense_id: str, new_amount: str
) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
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


def _inspect_exchange_tables(db_path: Path) -> dict[str, Any]:
    with closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    ) as db:
        receipts = [
            str(r[0])
            for r in db.execute(
                "SELECT operation_id FROM exchange_operation_receipts "
                "ORDER BY committed_at, operation_id"
            ).fetchall()
        ]
        outbound = [
            str(r[0])
            for r in db.execute(
                "SELECT delivery_state FROM exchange_outbound_operations "
                "ORDER BY created_at, operation_id"
            ).fetchall()
        ]
        return {"receipts": receipts, "outbound_states": outbound}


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
    nonce = "e" * 32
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
            "device_name": "Backup Restore Test Phone",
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
            "notes": "启用后手机新增",
            "receipt_ids": [],
            "allow_shared_receipts": False,
            "budget_item_id": None,
            "settles_budget": False,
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


def test_pre_enable_backup_failure_keeps_unenabled_and_blocks_pairing_server(tmp_path: Path):
    """Backup failure leaves temp normal-app DB unenabled and rejected by pairing server."""
    source_db = tmp_path / "fail-src" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    _create_fictional_multi_trip_db(source_db)

    with (
        patch(
            "desktop.sync_database.d1_backup.create_backup",
            side_effect=OSError("simulated backup write error"),
        ),
        pytest.raises(ValueError, match="sync_pre_enable_backup_failed"),
    ):
        enable_source_sync(source_db)

    assert inspect_sync_database(source_db)["status"] == "unenabled"
    with pytest.raises(ValueError, match="sync_not_enabled"):
        ForegroundPairingServer(
            state_dir=tmp_path / "state-fail",
            bind_host="127.0.0.1",
            port=0,
            trip_db=source_db,
            allow_source_sync=True,
        )


def test_pre_enable_backup_restore_matches_original_keeps_source_intact_and_blocks_old_phone(
    tmp_path: Path,
):
    """Full Item 11 lifecycle: pre-enable backup -> sync edits -> restore -> old-phone blocked."""
    source_db = tmp_path / "source-app" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    state_dir = tmp_path / "pairing-state"
    backup_pkg = tmp_path / "pre-sync-backup-pkg"

    meta = _create_fictional_multi_trip_db(source_db)
    t1 = meta["trip1"]
    t2 = meta["trip2"]
    snapshot_before_enable = _read_normal_app_snapshot(source_db)

    # 1. First enable creates & verifies D1 pre-enable backup before mutating source_db.
    enabled = enable_source_sync(source_db, backup_dir=backup_pkg)
    ds_source = enabled["dataset_id"]
    assert enabled["pre_enable_backup"]["path"] == str(backup_pkg.resolve())
    assert enabled["pre_enable_backup"]["created"] is True
    backup_sha = enabled["pre_enable_backup"]["sha256"]
    assert d1_backup.verify_backup(backup_pkg)["sha256"] == backup_sha

    # Repeat enable preserves dataset_id and existing backup without overwriting.
    repeat = enable_source_sync(source_db)
    assert repeat["reused"] is True and repeat["dataset_id"] == ds_source
    assert repeat["pre_enable_backup"]["path"] == str(backup_pkg.resolve())
    assert repeat["pre_enable_backup"]["reused"] is True

    # 2. Perform real post-enable sync activity on source_db (mobile add, edits, confirmed+unsent).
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
            device_id="phone-item11",
            source_device_id="mobile-item11",
            dataset_id=ds_source,
            travel_id=t1["travel_id"],
            branch_id=t1["main_branch_id"],
        )
        gv1 = mobile["grant_version"]

        code, created = _mobile_call(
            srv,
            mobile,
            "POST",
            "/exchange/expense-create",
            grant_version=gv1,
            body=_expense_create_cmd(
                dataset_id=ds_source,
                source_device_id=mobile["source_device_id"],
                operation_id="op-i11-1",
                travel_id=t1["travel_id"],
                branch_id=t1["main_branch_id"],
                entity_id="exp-i11-1",
                expected_revision_id=t1["main_head_id"],
                title="平江路苏式面",
                amount_cents=1723,
            ),
        )
        assert code == 200 and created["ok"] is True

        # Desktop edits 17.23 -> 21.50; mobile pulls & confirms (`confirmed`).
        _normal_app_edit_expense_amount(
            source_db, branch_id=t1["main_branch_id"], expense_id="exp-i11-1", new_amount="21.50"
        )
        code, pulled = _mobile_call(
            srv, mobile, "POST", "/exchange/expense-patch/pull", grant_version=gv1, body={}
        )
        assert code == 200 and len(pulled["items"]) == 1
        code, confirmed = _mobile_call(
            srv,
            mobile,
            "POST",
            "/exchange/expense-patch/confirm",
            grant_version=gv1,
            body=_confirm_body(pulled["items"][0], mobile_rev="m-i11-2"),
        )
        assert code == 200 and confirmed["confirmed"] is True

        # Second desktop edit (21.50 -> 24.00) leaves an `unsent` outbound patch, plus +35.00 local.
        _normal_app_edit_expense_amount(
            source_db, branch_id=t1["main_branch_id"], expense_id="exp-i11-1", new_amount="24.00"
        )
        _normal_app_add_expense(
            source_db,
            branch_id=t1["main_branch_id"],
            title="拙政园门票",
            amount="35.00",
            request_id="i11-post-enable-ticket",
        )
    finally:
        srv.stop()

    source_snapshot_post_sync = _read_normal_app_snapshot(source_db)
    source_exchange_post_sync = _inspect_exchange_tables(source_db)
    assert source_snapshot_post_sync[t1["travel_id"]]["branches"][t1["main_branch_id"]][
        "total_cents"
    ] == (8635 + 2400 + 3500)
    assert source_exchange_post_sync == {
        "receipts": ["op-i11-1"],
        "outbound_states": ["confirmed", "unsent"],
    }

    # 3. Restore the pre-enable backup into a fresh independent directory via D1 restore_backup().
    restored = d1_backup.restore_backup(backup_pkg, tmp_path / "restored-from-pre-backup")
    restored_db = Path(restored["path"])
    assert restored["sha256"] == backup_sha

    # Restored copy matches exact pre-enable trips, branches, versions, and ledgers (0 sync data).
    restored_snapshot = _read_normal_app_snapshot(restored_db)
    assert restored_snapshot == snapshot_before_enable
    assert _inspect_exchange_tables(restored_db) == {"receipts": [], "outbound_states": []}

    # Original source_db post-enable edits, receipts, outbound queue, and identity are untouched!
    assert _read_normal_app_snapshot(source_db) == source_snapshot_post_sync
    assert _inspect_exchange_tables(source_db) == source_exchange_post_sync
    assert inspect_sync_database(source_db)["dataset_id"] == ds_source

    # 4. Old paired phone CANNOT access the restored copy:
    # 4a. Before enabling restored_db -> server refuses to open it (`sync_not_enabled`).
    assert inspect_sync_database(restored_db)["status"] == "unenabled"
    with pytest.raises(ValueError, match="sync_not_enabled"):
        ForegroundPairingServer(
            state_dir=state_dir,
            bind_host="127.0.0.1",
            port=0,
            trip_db=restored_db,
            allow_source_sync=True,
        )

    # 4b. Even if restored_db is explicitly enabled (mints distinct ds_restored != ds_source),
    #     old paired phone holding ds_source grant in the SAME state_dir is rejected across ALL 7
    #     LAN endpoints (`403 exchange_not_authorized`) with zero leakage & zero mutation!
    restored_enabled = enable_source_sync(restored_db)
    ds_restored = restored_enabled["dataset_id"]
    assert ds_restored != ds_source

    srv_restored = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=restored_db,
        allow_source_sync=True,
    )
    srv_restored.start()
    try:
        probes: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", "/exchange/scope", None),
            ("GET", "/exchange/expense-snapshot", None),
            ("GET", "/exchange/itinerary-snapshot", None),
            (
                "POST",
                "/exchange/expense-create",
                _expense_create_cmd(
                    dataset_id=ds_source,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-old-phone-on-restored",
                    travel_id=t1["travel_id"],
                    branch_id=t1["main_branch_id"],
                    entity_id="exp-old-phone-on-restored",
                    expected_revision_id=t1["main_head_id"],
                    title="旧手机尝试写恢复副本",
                    amount_cents=500,
                ),
            ),
            (
                "POST",
                "/exchange/receipt-lookup",
                {
                    "profile": "p1-host-query-1",
                    "kind": "receipt.lookup",
                    "operation": {
                        "dataset_id": ds_source,
                        "source_device_id": mobile["source_device_id"],
                        "operation_id": "op-i11-1",
                    },
                },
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
                            "operation_id": "fake-patch-op",
                        }
                    },
                },
            ),
        ]
        for include_v2 in (True, False):
            for method, path, body in probes:
                gv_hdr = gv1 if (include_v2 and path != "/exchange/scope") else None
                code, resp = _mobile_call(
                    srv_restored,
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
                raw = json.dumps(resp, ensure_ascii=False)
                assert t1["title"] not in raw and t2["title"] not in raw and ds_restored not in raw
    finally:
        srv_restored.stop()

    # Restored copy remained identical to pre-enable snapshot; original source_db still works!
    assert _read_normal_app_snapshot(restored_db) == snapshot_before_enable
    assert _inspect_exchange_tables(restored_db) == {"receipts": [], "outbound_states": []}

    srv_orig = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    srv_orig.start()
    try:
        code, sc = _mobile_call(srv_orig, mobile, "GET", "/exchange/scope")
        assert code == 200 and sc["scope"]["dataset_id"] == ds_source
        code, pull = _mobile_call(
            srv_orig, mobile, "POST", "/exchange/expense-patch/pull", grant_version=gv1, body={}
        )
        assert code == 200 and len(pull["items"]) == 1
    finally:
        srv_orig.stop()
