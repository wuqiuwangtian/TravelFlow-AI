"""End-to-end verification for Roadmap Item 13: console source-sync enablement.

Verifies on temporary fictional trips created through real normal-application FastAPI routes:
1. Console manager discovers the actual database reported by a running `application` instance,
   lists non-archived trips/branches read-only, and previews target + backup location before
   any mutation.
2. Backup failure during enablement (existing target dir) keeps the DB strictly unenabled and
   leaves `sync-config.json` unchanged; retrying with a valid path succeeds and creates a
   D1-verified backup whose location is surfaced in the snapshot.
3. Starting sync on the enabled source DB (`--allow-source-sync`), pairing/authorizing a mobile
   reference client on a non-default branch, writing an expense, editing via normal-app PUT,
   and confirming updates the exact branch ledger, receipts, and outbound queue while leaving
   other branches/trips untouched.
4. Reopening the manager (fresh `LanSyncManager` instance, even with app stopped) still points
   to the exact source DB, dataset_id, branch, and verified backup location.
5. Switching back to the original isolated-trip entry (`source_mode="isolated"`) and switching
   to a second normal-app DB never transfers existing grants (old tokens get 403
   `exchange_not_authorized`), while the isolated entry remains fully operational.
6. A D1 restored copy of an enabled DB requires explicit `allow_restored_copy=True` confirmation
   and receives a distinct `dataset_id`.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import httpx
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
from desktop.lan_pairing import compute_sas_code, pinned_https_request  # noqa: E402
from desktop.lan_sync import LanSyncManager  # noqa: E402
from desktop.runtime import mode, prepare  # noqa: E402
from desktop.sync_database import inspect_sync_database  # noqa: E402


@asynccontextmanager
async def _open_normal_app_client(db_path: Path):
    conn = await create_connection(db_path)
    try:
        settings = Settings(_env_file=None, amap_api_key=None)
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
                yield client
    finally:
        await conn.close()


def _create_fictional_normal_db(db_path: Path, *, primary_title: str, secondary_title: str) -> dict:
    async def _seed() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            s1 = (await client.post("/api/sessions", json={"title": primary_title})).json()
            t1_id = s1["session"]["id"]
            t1_main = s1["branches"][0]["id"]
            t1_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": primary_title, "session_id": t1_id, "branch_id": t1_main},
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
            t1_fork_head = (await client.get(f"/api/branches/{t1_fork}/versions")).json()["items"][
                -1
            ]["id"]
            exp1 = await client.post(
                f"/api/versions/{t1_v1}/expenses",
                json={
                    "title": "虚构评弹茶座",
                    "amount": "86.35",
                    "category": "meal",
                    "request_id": f"seed-{t1_id}-1",
                },
            )
            assert exp1.status_code == 200, exp1.text

            s2 = (await client.post("/api/sessions", json={"title": secondary_title})).json()
            t2_id = s2["session"]["id"]
            t2_main = s2["branches"][0]["id"]
            t2_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": secondary_title, "session_id": t2_id, "branch_id": t2_main},
                )
            ).json()["version_id"]
            exp2 = await client.post(
                f"/api/versions/{t2_v1}/expenses",
                json={
                    "title": "虚构渡轮船票",
                    "amount": "55.00",
                    "category": "ticket",
                    "request_id": f"seed-{t2_id}-1",
                },
            )
            assert exp2.status_code == 200, exp2.text
            return {
                "trip1_id": t1_id,
                "trip1_main_branch": t1_main,
                "trip1_fork_branch": t1_fork,
                "trip1_fork_head": t1_fork_head,
                "trip2_id": t2_id,
                "trip2_main_branch": t2_main,
            }

    return asyncio.run(_seed())


def _desktop_put_expense(
    db_path: Path, *, version_id: str, expense_id: str, title: str, amount: str
) -> str:
    async def _run() -> str:
        async with _open_normal_app_client(db_path) as client:
            resp = await client.put(
                f"/api/versions/{version_id}/expenses/{expense_id}",
                json={
                    "title": title,
                    "amount": amount,
                    "category": "meal",
                    "notes": "item13-test",
                },
            )
            assert resp.status_code == 200, resp.text
            return str(resp.json()["version"]["id"])

    return asyncio.run(_run())


def _fake_app_runtime(db_path: Path) -> dict[str, Any]:
    resolved = str(db_path.resolve())
    return {
        "ready": True,
        "checked_at": 1000,
        "selection": {
            "profile": "application",
            "mode": mode(),
            "database": resolved,
            "env_file": str(db_path.parent / "dummy.env"),
        },
        "services": [
            {"role": "backend", "port": 18800, "database": resolved, "healthy": True},
            {"role": "frontend", "port": 18801, "healthy": True},
        ],
    }


def _pair_and_authorize(
    manager: LanSyncManager,
    *,
    device_id: str,
    device_name: str,
    source_device_id: str,
) -> dict[str, Any]:
    bundle = manager.open_pairing(ttl_seconds=120)
    host, port, pin = bundle["lan_host"], int(bundle["lan_port"]), bundle["cert_sha256"]
    nonce = f"nonce-{device_id}"
    st_r, req = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/request",
        expected_cert_sha256=pin,
        body={
            "pairing_session_id": bundle["pairing_session_id"],
            "pairing_code": bundle["pairing_code"],
            "device_id": device_id,
            "device_name": device_name,
            "client_nonce": nonce,
        },
    )
    assert st_r == 200
    sas = compute_sas_code(
        pairing_code=bundle["pairing_code"],
        cert_sha256=pin,
        pairing_session_id=bundle["pairing_session_id"],
        device_id=device_id,
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    manager.approve(request_id=req["request_id"], sas_code=sas)
    st_c, comp = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/complete",
        expected_cert_sha256=pin,
        body={
            "request_id": req["request_id"],
            "device_id": device_id,
            "client_nonce": nonce,
            "sas_code": sas,
        },
    )
    assert st_c == 200
    grant_resp = manager.authorize_trip(
        device_id=device_id,
        source_device_id=source_device_id,
        can_read_expense_snapshot=True,
        can_read_itinerary_snapshot=True,
    )
    return {
        "device_id": device_id,
        "source_device_id": source_device_id,
        "token": str(comp["device_token"]),
        "host": host,
        "port": port,
        "pin": pin,
        "grant": grant_resp["grant"],
        "headers": {
            "Authorization": f"Bearer {comp['device_token']}",
            "X-Device-Id": device_id,
        },
    }


def _make_create_bytes(
    *,
    dataset_id: str,
    source_device_id: str,
    operation_id: str,
    travel_id: str,
    branch_id: str,
    entity_id: str,
    expected_revision_id: str,
    amount_cents: int,
    title: str,
) -> bytes:
    return json.dumps(
        {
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
                "notes": "item13-test",
                "receipt_ids": [],
                "allow_shared_receipts": False,
                "budget_item_id": None,
                "settles_budget": False,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _read_branch_state(db_path: Path, branch_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        head = db.execute(
            "SELECT v.id, p.itinerary FROM versions v JOIN plans p ON p.version_id = v.id "
            "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
        assert head is not None
        expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
        receipts = db.execute(
            "SELECT operation_id, source_device_id, entity_id FROM exchange_operation_receipts "
            "WHERE branch_id = ?",
            (branch_id,),
        ).fetchall()
        outbound = db.execute(
            "SELECT operation_id, entity_id, delivery_state FROM exchange_outbound_operations "
            "WHERE branch_id = ?",
            (branch_id,),
        ).fetchall()
        return {
            "head": str(head["id"]),
            "total_cents": sum(int(e["amount_cents"]) for e in expenses),
            "expenses": {str(e["id"]): int(e["amount_cents"]) for e in expenses},
            "receipts": [dict(r) for r in receipts],
            "outbound": [dict(o) for o in outbound],
        }


def test_console_source_sync_preview_backup_retry_reopen_and_switch_isolation(
    tmp_path: Path, monkeypatch
):
    """Full Item 13 lifecycle across normal-app DB 1, reopen, isolated fallback, and DB 2."""
    monkeypatch.setenv("TRAVELFLOW_SYNC_PYTHON", sys.executable)
    console_dir = prepare(tmp_path / "console-state")
    db1 = tmp_path / "app-db-1" / "travel.sqlite"
    db1.parent.mkdir(mode=0o700)
    seed1 = _create_fictional_normal_db(
        db1, primary_title="虚构苏州三日游", secondary_title="虚构南京两日游"
    )
    rt1 = _fake_app_runtime(db1)

    mgr = LanSyncManager(console_dir)

    # 1. Read-only discovery of running normal-app DB (DB stays strictly unenabled).
    snap0 = mgr.snapshot(rt1)
    assert snap0["source_mode"] == "isolated"
    assert snap0["runtime_source"]["available"] is True
    assert snap0["runtime_source"]["database"] == str(db1.resolve())
    assert snap0["runtime_source"]["status"] == "unenabled"
    assert snap0["runtime_source"]["can_enable"] is True
    assert len(snap0["runtime_source"]["trips"]) == 2
    assert inspect_sync_database(db1)["status"] == "unenabled"

    # 2. Preview non-default branch with an already-existing backup dir -> backup fails cleanly!
    occupied_dir = tmp_path / "occupied-backup-dir"
    occupied_dir.mkdir()
    (occupied_dir / "keep.txt").write_text("keep", encoding="utf-8")

    prev_bad = mgr.preview_source_sync(
        runtime=rt1,
        travel_id=seed1["trip1_id"],
        branch_id=seed1["trip1_fork_branch"],
        backup_dir=str(occupied_dir),
    )
    assert prev_bad["database"] == str(db1.resolve())
    assert prev_bad["branch_id"] == seed1["trip1_fork_branch"]
    assert prev_bad["backup_location"] == str(occupied_dir.resolve())
    assert prev_bad["will_switch_source"] is True

    try:
        mgr.enable_runtime_source(runtime=rt1, confirmation=prev_bad["confirmation"])
        raise AssertionError("Expected backup failure on occupied directory")
    except ValueError as exc:
        assert "启用前备份失败" in str(exc)

    # DB remains unenabled, existing dir untouched, config still points to isolated!
    assert inspect_sync_database(db1)["status"] == "unenabled"
    assert (occupied_dir / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert mgr.snapshot(rt1)["source_mode"] == "isolated"

    # 3. Retry with a fresh explicit backup path -> preview -> confirm -> succeeds!
    good_backup_dir = tmp_path / "verified-pre-backup-1"
    prev_ok = mgr.preview_source_sync(
        runtime=rt1,
        travel_id=seed1["trip1_id"],
        branch_id=seed1["trip1_fork_branch"],
        backup_dir=str(good_backup_dir),
    )
    enabled1 = mgr.enable_runtime_source(runtime=rt1, confirmation=prev_ok["confirmation"])
    dataset1 = enabled1["dataset_id"]
    assert Path(enabled1["pre_enable_backup"]["path"]) == good_backup_dir.resolve()
    verified_pkg = d1_backup.verify_backup(good_backup_dir)
    assert verified_pkg["sha256"] == enabled1["pre_enable_backup"]["sha256"]

    snap_en = mgr.snapshot(rt1)
    assert snap_en["source_mode"] == "runtime_source"
    assert snap_en["source_database"] == str(db1.resolve())
    assert snap_en["pre_enable_backup"]["path"] == str(good_backup_dir.resolve())
    assert snap_en["trip"]["dataset_id"] == dataset1
    assert snap_en["trip"]["travel_id"] == seed1["trip1_id"]
    assert snap_en["trip"]["branch_id"] == seed1["trip1_fork_branch"]

    # 4. Start sync service on enabled source DB, pair & authorize mobile, create + edit + confirm!
    mgr.start(bind_host="127.0.0.1", port=0)
    try:
        dev1 = _pair_and_authorize(
            mgr,
            device_id="item13-dev-1",
            device_name="原库测试手机 1",
            source_device_id="item13-biz-1",
        )
        st_c, res_c = pinned_https_request(
            dev1["host"],
            dev1["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=dev1["pin"],
            raw_body=_make_create_bytes(
                dataset_id=dataset1,
                source_device_id="item13-biz-1",
                operation_id="op-i13-create-1",
                travel_id=seed1["trip1_id"],
                branch_id=seed1["trip1_fork_branch"],
                entity_id="exp-i13-1",
                expected_revision_id=seed1["trip1_fork_head"],
                amount_cents=1723,
                title="园林船票",
            ),
            headers=dev1["headers"],
        )
        assert st_c == 200 and res_c["ok"] is True
        v_created = res_c["receipt"]["result_revision_id"]

        _desktop_put_expense(
            db1,
            version_id=v_created,
            expense_id="exp-i13-1",
            title="园林船票",
            amount="21.50",
        )
        st_p, pull_res = pinned_https_request(
            dev1["host"],
            dev1["port"],
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=dev1["pin"],
            body={},
            headers=dev1["headers"],
        )
        assert st_p == 200 and len(pull_res["items"]) == 1
        patch_item = pull_res["items"][0]
        confirm_body = {
            "ok": True,
            "replayed": False,
            "state": "committed",
            "receipt": {
                "operation": {
                    "dataset_id": patch_item["dataset_id"],
                    "source_device_id": patch_item["source_device_id"],
                    "operation_id": patch_item["operation_id"],
                },
                "kind": "expense.patch",
                "canonical_profile": "p1-host-intent-c14n-1",
                "intent_sha256": patch_item["intent_sha256"],
                "effect": "changed",
                "result_revision_id": "m-i13-rev-2",
                "synced_desktop_revision_id": patch_item["source_revision_id"],
                "travel_id": seed1["trip1_id"],
                "branch_id": seed1["trip1_fork_branch"],
                "entity_id": "exp-i13-1",
                "origin_direction": "received",
            },
        }
        st_cf, cf_res = pinned_https_request(
            dev1["host"],
            dev1["port"],
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=dev1["pin"],
            body=confirm_body,
            headers=dev1["headers"],
        )
        assert st_cf == 200 and cf_res["confirmed"] is True
    finally:
        mgr.stop()

    # Verify ledger, receipt, outbound queue on fork branch & untouched main/trip2!
    fork_st = _read_branch_state(db1, seed1["trip1_fork_branch"])
    assert fork_st["total_cents"] == 2150
    assert len(fork_st["receipts"]) == 1
    assert [o["delivery_state"] for o in fork_st["outbound"]] == ["confirmed"]
    assert _read_branch_state(db1, seed1["trip1_main_branch"])["total_cents"] == 8635
    assert _read_branch_state(db1, seed1["trip2_main_branch"])["total_cents"] == 5500

    # 5. Reopen a brand-new LanSyncManager (even with runtime=None): still points to db1 & backup!
    mgr2 = LanSyncManager(console_dir)
    snap_reopen = mgr2.snapshot(None)
    assert snap_reopen["source_mode"] == "runtime_source"
    assert snap_reopen["source_database"] == str(db1.resolve())
    assert snap_reopen["pre_enable_backup"]["path"] == str(good_backup_dir.resolve())
    assert snap_reopen["trip"]["dataset_id"] == dataset1
    assert snap_reopen["trip"]["branch_id"] == seed1["trip1_fork_branch"]
    assert snap_reopen["trip"]["paid_cents"] == 2150
    assert snap_reopen["trip"]["confirmed_outbound_count"] == 1
    assert snap_reopen["trip"]["pending_outbound_count"] == 0

    # Restart sync on db1: dev1 still reconnects cleanly (200 on /exchange/scope)!
    started2 = mgr2.start()
    try:
        st_sc, sc_res = pinned_https_request(
            started2["lan_host"],
            int(started2["lan_port"]),
            "GET",
            "/exchange/scope",
            expected_cert_sha256=dev1["pin"],
            headers=dev1["headers"],
        )
        assert st_sc == 200 and sc_res["scope"]["dataset_id"] == dataset1
    finally:
        mgr2.stop()

    # 6. Switch back to original isolated entry: old grant NEVER auto-transfers; isolated works!
    mgr2.switch_source_mode(source_mode="isolated")
    snap_iso = mgr2.snapshot(rt1)
    assert snap_iso["source_mode"] == "isolated"

    started_iso = mgr2.start()
    try:
        snap_iso_run = mgr2.snapshot(rt1)
        assert snap_iso_run["source_mode"] == "isolated"
        assert snap_iso_run["trip"]["dataset_id"] != dataset1
        # Existing grant from db1 is preserved with other_dataset=True (NOT transferred).
        assert snap_iso_run["exchange_grants"][0]["dataset_id"] == dataset1
        assert snap_iso_run["exchange_grants"][0]["other_dataset"] is True

        # Device 1 (authorized on db1) is REJECTED with 403 on isolated entry!
        st_old_iso, old_iso_res = pinned_https_request(
            started_iso["lan_host"],
            int(started_iso["lan_port"]),
            "GET",
            "/exchange/scope",
            expected_cert_sha256=dev1["pin"],
            headers=dev1["headers"],
        )
        assert st_old_iso == 403 and old_iso_res["error"] == "exchange_not_authorized"

        # Original isolated entry still works for a newly authorized device!
        dev_iso = _pair_and_authorize(
            mgr2,
            device_id="item13-iso-dev",
            device_name="隔离手机",
            source_device_id="item13-iso-biz",
        )
        st_iso_ok, iso_sc = pinned_https_request(
            dev_iso["host"],
            dev_iso["port"],
            "GET",
            "/exchange/scope",
            expected_cert_sha256=dev_iso["pin"],
            headers=dev_iso["headers"],
        )
        assert (
            st_iso_ok == 200 and iso_sc["scope"]["travel_id"] == snap_iso_run["trip"]["travel_id"]
        )
    finally:
        mgr2.stop()

    # 7. Switch to a SECOND normal-app DB (db2): neither db1 grant nor isolated grant transfers!
    db2 = tmp_path / "app-db-2" / "travel.sqlite"
    db2.parent.mkdir(mode=0o700)
    seed2 = _create_fictional_normal_db(
        db2, primary_title="虚构杭州两日游", secondary_title="虚构厦门两日游"
    )
    rt2 = _fake_app_runtime(db2)
    prev2 = mgr2.preview_source_sync(
        runtime=rt2,
        travel_id=seed2["trip1_id"],
        branch_id=seed2["trip1_main_branch"],
        backup_dir="",
    )
    assert prev2["other_source_grant_count"] == 2
    en2 = mgr2.enable_runtime_source(runtime=rt2, confirmation=prev2["confirmation"])
    dataset2 = en2["dataset_id"]
    assert dataset2 != dataset1

    started_db2 = mgr2.start()
    try:
        for old_hdr in (dev1["headers"], dev_iso["headers"]):
            st_rej, rej_body = pinned_https_request(
                started_db2["lan_host"],
                int(started_db2["lan_port"]),
                "GET",
                "/exchange/scope",
                expected_cert_sha256=dev1["pin"],
                headers=old_hdr,
            )
            assert st_rej == 403 and rej_body["error"] == "exchange_not_authorized"
    finally:
        mgr2.stop()


def test_console_source_sync_restored_copy_requires_explicit_confirmation(tmp_path: Path):
    """Restoring an enabled source DB to a new path requires explicit restored-copy confirm."""
    console_dir = prepare(tmp_path / "console-restored")
    orig_db = tmp_path / "orig" / "travel.sqlite"
    orig_db.parent.mkdir(mode=0o700)
    seed = _create_fictional_normal_db(
        orig_db, primary_title="虚构成都两日游", secondary_title="虚构重庆两日游"
    )
    mgr = LanSyncManager(console_dir)

    # Enable orig_db first, then create a D1 backup of enabled orig_db and restore it elsewhere.
    rt_orig = _fake_app_runtime(orig_db)
    p1 = mgr.preview_source_sync(
        runtime=rt_orig, travel_id=seed["trip1_id"], branch_id=seed["trip1_main_branch"]
    )
    en1 = mgr.enable_runtime_source(runtime=rt_orig, confirmation=p1["confirmation"])
    ds_orig = en1["dataset_id"]

    pkg = d1_backup.create_backup(orig_db, tmp_path / "d1-copy-pkg")
    restored = d1_backup.restore_backup(Path(pkg["path"]), tmp_path / "restored-dir")
    copy_db = Path(restored["path"])
    rt_copy = _fake_app_runtime(copy_db)

    p_copy = mgr.preview_source_sync(
        runtime=rt_copy, travel_id=seed["trip1_id"], branch_id=seed["trip1_main_branch"]
    )
    assert p_copy["needs_restored_copy_confirm"] is True

    try:
        mgr.enable_runtime_source(
            runtime=rt_copy, confirmation=p_copy["confirmation"], allow_restored_copy=False
        )
        raise AssertionError("Restored copy must fail closed without explicit confirm")
    except ValueError as exc:
        assert "恢复副本" in str(exc)

    en_copy = mgr.enable_runtime_source(
        runtime=rt_copy, confirmation=p_copy["confirmation"], allow_restored_copy=True
    )
    assert en_copy["dataset_id"] != ds_orig
    assert en_copy["kind"] == "restored_copy"


def test_lock_held_with_unresponsive_health_blocks_enable_and_switch_until_real_stop(
    tmp_path: Path, monkeypatch
):
    """Real server holding server.lock with unresponsive /control/health blocks both actions."""
    from desktop.lan_sync import _is_state_dir_locked

    monkeypatch.setenv("TRAVELFLOW_SYNC_PYTHON", sys.executable)
    console_dir = prepare(tmp_path / "console-lock-guard")
    db1 = tmp_path / "app-db-1" / "travel.sqlite"
    db2 = tmp_path / "app-db-2" / "travel.sqlite"
    db1.parent.mkdir(mode=0o700)
    db2.parent.mkdir(mode=0o700)
    seed1 = _create_fictional_normal_db(
        db1, primary_title="虚构杭州三日游", secondary_title="虚构宁波两日游"
    )
    seed2 = _create_fictional_normal_db(
        db2, primary_title="虚构厦门两日游", secondary_title="虚构泉州两日游"
    )
    rt1 = _fake_app_runtime(db1)
    rt2 = _fake_app_runtime(db2)

    mgr = LanSyncManager(console_dir)
    p1 = mgr.preview_source_sync(
        runtime=rt1, travel_id=seed1["trip1_id"], branch_id=seed1["trip1_fork_branch"]
    )
    en1 = mgr.enable_runtime_source(runtime=rt1, confirmation=p1["confirmation"])
    ds1 = en1["dataset_id"]

    # Start real sync service on db1, pair & authorize a device so grants exist.
    mgr.start(bind_host="127.0.0.1", port=0)
    try:
        dev1 = _pair_and_authorize(
            mgr,
            device_id="lock-guard-phone-1",
            device_name="锁校验测试手机",
            source_device_id="lock-guard-biz-1",
        )
        assert dev1["headers"]["X-Device-Id"] == "lock-guard-phone-1"
        assert _is_state_dir_locked(mgr.pairing_dir) is True

        # Preview db2 while old service on db1 is still running.
        p2 = mgr.preview_source_sync(
            runtime=rt2, travel_id=seed2["trip1_id"], branch_id=seed2["trip1_fork_branch"]
        )
        cfg_before = json.loads(mgr.config_path.read_text(encoding="utf-8"))

        # Simulate /control/health failing / timing out while real server still holds server.lock!
        # Also test a fresh manager (self._proc is None) to prove the lock check works alone.
        mgr_reopened = LanSyncManager(console_dir)
        p2_re = mgr_reopened.preview_source_sync(
            runtime=rt2, travel_id=seed2["trip1_id"], branch_id=seed2["trip1_fork_branch"]
        )
        orig_call_mgr = mgr._control_call
        orig_call_re = mgr_reopened._control_call

        def _drop_health(orig):
            def _wrapped(method, path, body=None, *, timeout=4.0):
                if path == "/control/health":
                    return None
                return orig(method, path, body, timeout=timeout)

            return _wrapped

        monkeypatch.setattr(mgr, "_control_call", _drop_health(orig_call_mgr))
        monkeypatch.setattr(mgr_reopened, "_control_call", _drop_health(orig_call_re))

        # Snapshot must report unverified stop (lock still held).
        snap_unv = mgr_reopened.snapshot(rt2)
        assert snap_unv["running"] is False
        assert snap_unv["service_lock_held"] is True
        assert snap_unv["service_stop_unverified"] is True

        # 1) switch_source_mode MUST refuse on both original and reopened manager!
        for target_mgr in (mgr, mgr_reopened):
            try:
                target_mgr.switch_source_mode(source_mode="isolated")
                raise AssertionError("switch_source_mode must fail while server.lock is held")
            except ValueError as exc:
                assert "无法确认旧同步服务已完全停止" in str(exc)

        # 2) enable_runtime_source MUST refuse on both managers, keeping db2 unenabled!
        for target_mgr, prev_tok in (
            (mgr, p2["confirmation"]),
            (mgr_reopened, p2_re["confirmation"]),
        ):
            try:
                target_mgr.enable_runtime_source(runtime=rt2, confirmation=prev_tok)
                raise AssertionError("enable_runtime_source must fail while server.lock is held")
            except ValueError as exc:
                assert "无法确认旧同步服务已完全停止" in str(exc)

        # Config, device grants, and db2 state MUST remain completely untouched!
        assert json.loads(mgr.config_path.read_text(encoding="utf-8")) == cfg_before
        assert inspect_sync_database(db2)["status"] == "unenabled"
        snap_after_fail = mgr_reopened.snapshot(rt2)
        assert snap_after_fail["source_mode"] == "runtime_source"
        assert snap_after_fail["source_database"] == str(db1.resolve())
        assert len(snap_after_fail["exchange_grants"]) == 1
        assert snap_after_fail["exchange_grants"][0]["dataset_id"] == ds1
        assert snap_after_fail["source_preview"] is not None

        # Restore health & cleanly stop the real sync service -> lock released!
        monkeypatch.setattr(mgr, "_control_call", orig_call_mgr)
        monkeypatch.setattr(mgr_reopened, "_control_call", orig_call_re)
        mgr.stop()
        assert _is_state_dir_locked(mgr.pairing_dir) is False
    finally:
        if _is_state_dir_locked(mgr.pairing_dir):
            mgr.stop()

    # After clean stop, BOTH switch_source_mode AND enable_runtime_source succeed cleanly!
    sw = mgr_reopened.switch_source_mode(source_mode="isolated")
    assert sw["source_mode"] == "isolated"
    assert mgr_reopened.snapshot(rt2)["source_mode"] == "isolated"

    p2_retry = mgr_reopened.preview_source_sync(
        runtime=rt2, travel_id=seed2["trip1_id"], branch_id=seed2["trip1_fork_branch"]
    )
    en2 = mgr_reopened.enable_runtime_source(runtime=rt2, confirmation=p2_retry["confirmation"])
    assert en2["dataset_id"] != ds1
    assert inspect_sync_database(db2)["status"] == "enabled"
    assert mgr_reopened.snapshot(rt2)["source_mode"] == "runtime_source"
    assert mgr_reopened.snapshot(rt2)["source_database"] == str(db2.resolve())


def test_handoff_database_in_running_app_rejected_at_inspect_and_preview(
    tmp_path: Path, monkeypatch
):
    """A handoff DB (inspect kind='handoff', status='enabled') must route to isolated entry."""
    monkeypatch.setenv("TRAVELFLOW_SYNC_PYTHON", sys.executable)
    console_dir = prepare(tmp_path / "console-handoff-guard")
    mgr = LanSyncManager(console_dir)

    # Create a real isolated handoff database via the existing init flow.
    ctx = mgr._ensure_isolated_trip(Path(sys.executable))
    handoff_db = mgr.trip_db
    raw_info = inspect_sync_database(handoff_db)
    assert raw_info["kind"] == "handoff"
    assert raw_info["status"] == "enabled"

    # Running normal app pointing at that handoff DB must NOT be shown as enableable!
    rt_handoff = _fake_app_runtime(handoff_db)
    snap = mgr.snapshot(rt_handoff)
    rt_src = snap["runtime_source"]
    assert rt_src["available"] is True
    assert rt_src["kind"] == "handoff"
    assert rt_src["status"] == "handoff"
    assert rt_src["is_handoff"] is True
    assert rt_src["can_enable"] is False
    assert "隔离测试旅行" in (rt_src["reason"] or "")

    # Preview MUST fail immediately and direct straight to the isolated entry!
    try:
        mgr.preview_source_sync(
            runtime=rt_handoff,
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
        )
        raise AssertionError("preview_source_sync must reject kind=handoff immediately")
    except ValueError as exc:
        assert "隔离测试旅行" in str(exc)
    assert mgr.snapshot(rt_handoff)["source_preview"] is None
