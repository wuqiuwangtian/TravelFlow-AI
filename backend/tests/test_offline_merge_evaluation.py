"""Reproducible evaluation suite for Roadmap Item 14: offline concurrent edits & merge safety.

Evaluates current desktop + contract behavior on a temporary fictional normal-app SQLite DB
without modifying any production sync rules or published contracts:

1. Scenario 1: Mobile creates an expense offline while Desktop edits itinerary activities
   on the same trip branch (Order A: desktop-first + retries + rebase check;
   Order B: mobile-first + retries + desktop refresh).
2. Scenario 2: Desktop and Mobile each create a DIFFERENT expense offline on the same
   trip branch (Order A & Order B + retries + read-only snapshot asymmetry).
3. Scenario 3: Both sides edit the SAME expense to DIFFERENT amounts offline
   - Explicitly verifies missing real entrypoints (no Mobile->Desktop /exchange/expense-patch,
     no desktop-originated expense outbound patch, misuse of expense-create rejected).
   - Order A: Real desktop PUT + pull + reference mobile receiver (`expense-patch-candidate.2`)
     holding local pending edit -> `local_pending_conflict` + real confirm + retry deadlock.
   - Order B: Standalone contract-sample evaluation of symmetric Mobile->Desktop patch arrival
     before vs after desktop edit, plus branch-wide vs entity-scoped `local_pending_conflict`.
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

from desktop.expense_patch_candidate import (  # noqa: E402
    PatchScope,
    apply_desktop_patch,
    init_mobile_replica,
)
from desktop.lan_pairing import compute_sas_code, pinned_https_request  # noqa: E402
from desktop.lan_sync import LanSyncManager  # noqa: E402
from desktop.runtime import mode as runtime_mode  # noqa: E402
from desktop.runtime import prepare  # noqa: E402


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


def _create_fictional_shared_baseline(db_path: Path) -> dict[str, Any]:
    """Seed a fictional normal-app DB with itinerary, fork branch, and baseline expense."""

    async def _seed() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            # Trip 1: 虚构苏州三日游 (main branch + forked non-main branch 虚构园林备选)
            s1 = (await client.post("/api/sessions", json={"title": "虚构苏州三日游"})).json()
            t1_id = s1["session"]["id"]
            t1_main = s1["branches"][0]["id"]
            t1_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "虚构苏州三日游", "session_id": t1_id, "branch_id": t1_main},
                )
            ).json()["version_id"]

            # Seed initial baseline expense on main branch so fork inherits it cleanly.
            base_exp_resp = await client.post(
                f"/api/versions/{t1_v1}/expenses",
                json={
                    "title": "共同起点虚构门票",
                    "amount": "86.35",
                    "category": "ticket",
                    "request_id": "seed-base-exp-1",
                },
            )
            assert base_exp_resp.status_code == 200, base_exp_resp.text
            t1_v2 = base_exp_resp.json()["version"]["id"]
            base_exp_id = base_exp_resp.json()["itinerary"]["expenses"][0]["id"]

            fork_resp = await client.post(
                f"/api/sessions/{t1_id}/branches",
                json={
                    "title": "虚构园林备选",
                    "parent_branch_id": t1_main,
                    "fork_version_id": t1_v2,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            t1_fork = next(b["id"] for b in fork_resp.json()["items"] if b["id"] != t1_main)
            fork_versions = (await client.get(f"/api/branches/{t1_fork}/versions")).json()["items"]
            t1_fork_head = fork_versions[-1]["id"]
            fork_detail = (await client.get(f"/api/versions/{t1_fork_head}")).json()
            day1_act = fork_detail["itinerary"]["days"][0]["activities"][0]

            # Trip 2: 虚构南京两日游 (isolation sentinel)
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
                    "title": "虚构渡轮船票",
                    "amount": "55.00",
                    "category": "ticket",
                    "request_id": "seed-trip2-exp-1",
                },
            )
            assert t2_exp.status_code == 200, t2_exp.text

            return {
                "trip1_id": t1_id,
                "trip1_main_branch": t1_main,
                "trip1_main_head": t1_v2,
                "trip1_fork_branch": t1_fork,
                "trip1_fork_head": t1_fork_head,
                "base_expense_id": base_exp_id,
                "day1_activity_id": day1_act["id"],
                "day1_activity_original_title": day1_act["title"],
                "trip2_id": t2_id,
                "trip2_main_branch": t2_main,
            }

    return asyncio.run(_seed())


def _fake_app_runtime(db_path: Path) -> dict[str, Any]:
    return {
        "ready": True,
        "checked_at": 1_700_000_000,
        "selection": {
            "profile": "application",
            "mode": runtime_mode(),
            "database": str(db_path.resolve()),
            "env_file": str(db_path.parent / "dummy.env"),
        },
        "services": [
            {
                "role": "backend",
                "port": 18881,
                "database": str(db_path.resolve()),
                "healthy": True,
            },
            {"role": "frontend", "port": 18882, "healthy": True},
        ],
    }


def _desktop_edit_day1_activity(
    db_path: Path, *, version_id: str, activity_id: str, new_title: str, new_notes: str
) -> tuple[int, dict[str, Any]]:
    async def _run() -> tuple[int, dict[str, Any]]:
        async with _open_normal_app_client(db_path) as client:
            detail_resp = await client.get(f"/api/versions/{version_id}")
            assert detail_resp.status_code == 200, detail_resp.text
            days = detail_resp.json()["itinerary"]["days"]
            act = next(a for a in days[0]["activities"] if a["id"] == activity_id)
            resp = await client.put(
                f"/api/versions/{version_id}/days/1/activities/{activity_id}",
                json={
                    "activity": {
                        "title": new_title,
                        "place_name": act["place_name"],
                        "city": act["city"],
                        "start_time": "10:00",
                        "duration_minutes": act["duration_minutes"],
                        "cost": act["cost"],
                        "cost_basis": act["cost_basis"],
                        "notes": new_notes,
                    }
                },
            )
            return resp.status_code, resp.json()

    return asyncio.run(_run())


def _desktop_create_expense(
    db_path: Path,
    *,
    version_id: str,
    title: str,
    amount: str,
    category: str,
    request_id: str,
) -> tuple[int, dict[str, Any]]:
    async def _run() -> tuple[int, dict[str, Any]]:
        async with _open_normal_app_client(db_path) as client:
            resp = await client.post(
                f"/api/versions/{version_id}/expenses",
                json={
                    "title": title,
                    "amount": amount,
                    "category": category,
                    "request_id": request_id,
                },
            )
            return resp.status_code, resp.json()

    return asyncio.run(_run())


def _desktop_put_expense(
    db_path: Path,
    *,
    version_id: str,
    expense_id: str,
    title: str,
    amount: str,
    category: str,
    notes: str = "",
) -> tuple[int, dict[str, Any]]:
    async def _run() -> tuple[int, dict[str, Any]]:
        async with _open_normal_app_client(db_path) as client:
            resp = await client.put(
                f"/api/versions/{version_id}/expenses/{expense_id}",
                json={
                    "title": title,
                    "amount": amount,
                    "category": category,
                    "notes": notes,
                },
            )
            return resp.status_code, resp.json()

    return asyncio.run(_run())


def _read_branch_snapshot(db_path: Path, branch_id: str) -> dict[str, Any]:
    """Read versions chain, ledger, day-1 activity, receipts, and outbound queue from SQLite."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        versions = [
            dict(r)
            for r in conn.execute(
                "SELECT id, seq, trigger, summary FROM versions "
                "WHERE branch_id = ? ORDER BY seq ASC",
                (branch_id,),
            ).fetchall()
        ]
        head_id = versions[-1]["id"]
        plan_row = conn.execute(
            "SELECT itinerary FROM plans WHERE version_id = ?", (head_id,)
        ).fetchone()
        itinerary = json.loads(plan_row["itinerary"] or "{}")
        expenses = itinerary.get("expenses") or []
        day1_acts = (itinerary.get("days") or [{}])[0].get("activities") or []
        receipts = [
            dict(r)
            for r in conn.execute(
                "SELECT dataset_id, source_device_id, operation_id, kind, entity_id, "
                "       effect, result_version_id, origin_direction "
                "FROM exchange_operation_receipts WHERE branch_id = ? "
                "ORDER BY committed_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        outbound = [
            dict(r)
            for r in conn.execute(
                "SELECT dataset_id, source_device_id, operation_id, kind, entity_id, "
                "       expected_revision_id, source_revision_id, delivery_state, "
                "       last_error, confirmed_effect "
                "FROM exchange_outbound_operations WHERE branch_id = ? "
                "ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        return {
            "head_id": head_id,
            "version_count": len(versions),
            "versions": versions,
            "expense_count": len(expenses),
            "paid_cents": sum(int(e.get("amount_cents", 0)) for e in expenses),
            "expenses_by_id": {e["id"]: int(e["amount_cents"]) for e in expenses},
            "day1_first_activity": day1_acts[0] if day1_acts else None,
            "receipt_count": len(receipts),
            "receipts": receipts,
            "outbound_count": len(outbound),
            "outbound": outbound,
        }


def _make_expense_create_bytes(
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
    category: str = "transport",
    notes: str = "offline-merge-eval",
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
                "category": category,
                "day": None,
                "activity_id": None,
                "notes": notes,
                "receipt_ids": [],
                "allow_shared_receipts": False,
                "budget_item_id": None,
                "settles_budget": False,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _seed_ref_replica(
    db_path: Path,
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    local_revision_id: str,
    synced_desktop_revision_id: str,
    amount_cents: int,
    pending_operations: list[dict[str, Any]] | None = None,
) -> None:
    init_mobile_replica(
        db_path,
        defaults={
            "dataset_id": dataset_id,
            "travel_id": travel_id,
            "branch_id": branch_id,
            "initial_local_revision_id": local_revision_id,
            "initial_synced_desktop_revision_id": synced_desktop_revision_id,
            "initial_expense": {
                "id": "exp-s3-shared",
                "title": "共同起点园林船票",
                "amount_cents": amount_cents,
                "currency": "CNY",
                "paid_on": None,
                "category": "transport",
                "notes": "shared-baseline",
                "updated_at": "2026-12-07T00:00:00Z",
            },
        },
        initial_pending=pending_operations,
    )


def _setup_enabled_source_and_mobile(
    tmp_path: Path,
    *,
    label: str,
    monkeypatch,
    read_snapshots: bool = True,
) -> dict[str, Any]:
    """Create a fresh fictional source DB, enable sync, start LAN server, and pair mobile."""
    monkeypatch.setenv("TRAVELFLOW_SYNC_PYTHON", sys.executable)
    case_dir = tmp_path / label
    console_dir = prepare(case_dir / "console-state")
    db_path = case_dir / "app-data" / "travel.sqlite"
    db_path.parent.mkdir(mode=0o700, parents=True)
    seed = _create_fictional_shared_baseline(db_path)
    rt = _fake_app_runtime(db_path)

    mgr = LanSyncManager(console_dir)
    prev = mgr.preview_source_sync(
        runtime=rt,
        travel_id=seed["trip1_id"],
        branch_id=seed["trip1_fork_branch"],
    )
    enabled = mgr.enable_runtime_source(runtime=rt, confirmation=prev["confirmation"])
    dataset_id = enabled["dataset_id"]

    mgr.start(bind_host="127.0.0.1", port=0)
    bundle = mgr.open_pairing(ttl_seconds=120)
    host, port, pin = bundle["lan_host"], int(bundle["lan_port"]), bundle["cert_sha256"]
    nonce = f"nonce-{label}"
    st_r, req = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/request",
        expected_cert_sha256=pin,
        body={
            "pairing_session_id": bundle["pairing_session_id"],
            "pairing_code": bundle["pairing_code"],
            "device_id": f"phone-{label}",
            "device_name": f"评估手机-{label}",
            "client_nonce": nonce,
        },
    )
    assert st_r == 200
    sas = compute_sas_code(
        pairing_code=bundle["pairing_code"],
        cert_sha256=pin,
        pairing_session_id=bundle["pairing_session_id"],
        device_id=f"phone-{label}",
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    mgr.approve(request_id=req["request_id"], sas_code=sas)
    st_c, comp = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/complete",
        expected_cert_sha256=pin,
        body={
            "request_id": req["request_id"],
            "device_id": f"phone-{label}",
            "client_nonce": nonce,
            "sas_code": sas,
        },
    )
    assert st_c == 200
    source_device_id = f"biz-phone-{label}"
    mgr.authorize_trip(
        device_id=f"phone-{label}",
        source_device_id=source_device_id,
        can_read_expense_snapshot=read_snapshots,
        can_read_itinerary_snapshot=read_snapshots,
    )
    base_headers = {
        "Authorization": f"Bearer {comp['device_token']}",
        "X-Device-Id": f"phone-{label}",
    }
    st_sc, sc_body = pinned_https_request(
        host,
        port,
        "GET",
        "/exchange/scope",
        expected_cert_sha256=pin,
        headers={**base_headers, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
    )
    assert st_sc == 200 and sc_body["ok"] is True
    grant_version = sc_body["scope"]["grant_version"]
    headers = {**base_headers, "X-Exchange-Grant-Version": grant_version}
    return {
        "mgr": mgr,
        "db_path": db_path,
        "seed": seed,
        "dataset_id": dataset_id,
        "host": host,
        "port": port,
        "pin": pin,
        "source_device_id": source_device_id,
        "base_headers": base_headers,
        "headers": headers,
        "grant_version": grant_version,
    }


def test_scenario1_mobile_create_expense_vs_desktop_edit_itinerary_both_orders_and_retries(
    tmp_path: Path, monkeypatch
):
    """Scenario 1: Mobile adds expense offline while Desktop edits itinerary on the same branch."""
    # ------------------------------------------------------------------
    # Order A: Desktop commits itinerary edit FIRST -> Mobile pushes stale create -> retries
    # ------------------------------------------------------------------
    ctx_a = _setup_enabled_source_and_mobile(tmp_path, label="s1-order-a", monkeypatch=monkeypatch)
    try:
        db = ctx_a["db_path"]
        seed = ctx_a["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]

        # 1. Desktop edits Day 1 activity on R0 -> commits R1 (ledger unchanged: 8635).
        st_d, body_d = _desktop_edit_day1_activity(
            db,
            version_id=r0,
            activity_id=seed["day1_activity_id"],
            new_title="拙政园早场游览",
            new_notes="桌面离线调整了开放时间",
        )
        assert st_d == 200, body_d
        r1 = body_d["version"]["id"]
        assert r1 != r0
        snap_after_desk = _read_branch_snapshot(db, fork_id)
        assert snap_after_desk["head_id"] == r1
        assert snap_after_desk["paid_cents"] == 8635
        assert snap_after_desk["receipt_count"] == 0
        assert snap_after_desk["outbound_count"] == 0
        assert snap_after_desk["day1_first_activity"]["title"] == "拙政园早场游览"

        # 2. Mobile delivers offline expense.create built against stale R0 -> 409 baseline_conflict!
        stale_cmd = _make_expense_create_bytes(
            dataset_id=ctx_a["dataset_id"],
            source_device_id=ctx_a["source_device_id"],
            operation_id="op-s1a-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s1a-mob-1",
            expected_revision_id=r0,
            amount_cents=1723,
            title="手机离线新增船票",
        )
        st_m1, res_m1 = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=stale_cmd,
            headers=ctx_a["headers"],
        )
        assert st_m1 == 409
        assert res_m1["ok"] is False
        assert res_m1["error"] == "baseline_conflict"
        assert res_m1["current_revision_id"] == r1

        # 3. Exact-bytes retry of stale command stays 409 baseline_conflict with zero writes.
        st_m1_retry, res_m1_retry = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=stale_cmd,
            headers=ctx_a["headers"],
        )
        assert st_m1_retry == 409 and res_m1_retry["error"] == "baseline_conflict"
        snap_after_reject = _read_branch_snapshot(db, fork_id)
        assert snap_after_reject["head_id"] == r1
        assert snap_after_reject["paid_cents"] == 8635
        assert snap_after_reject["receipt_count"] == 0
        assert snap_after_reject["outbound_count"] == 0

        # 4. Scope omits current_revision_id; mobile discovers R1 via baseline_conflict
        #    or read-only itinerary-snapshot (when authorized, default OFF).
        st_sc, sc_res = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "GET",
            "/exchange/scope",
            expected_cert_sha256=ctx_a["pin"],
            headers={**ctx_a["base_headers"], "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        assert st_sc == 200 and "current_revision_id" not in sc_res["scope"]
        st_it, it_res = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=ctx_a["pin"],
            headers=ctx_a["headers"],
        )
        assert st_it == 200 and it_res["ok"] is True
        assert it_res["snapshot"]["revision_id"] == r1
        assert it_res["snapshot"]["days"][0]["activities"][0]["title"] == "拙政园早场游览"

        # 5. Rebase probe (manual expected_revision_id=R1, NOT standardized in 0.1.0):
        #    Both desktop's itinerary edit and mobile's 1723 expense are preserved -> 10358 cents.
        rebased_cmd = _make_expense_create_bytes(
            dataset_id=ctx_a["dataset_id"],
            source_device_id=ctx_a["source_device_id"],
            operation_id="op-s1a-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s1a-mob-1",
            expected_revision_id=r1,
            amount_cents=1723,
            title="手机离线新增船票",
        )
        st_reb, res_reb = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=rebased_cmd,
            headers=ctx_a["headers"],
        )
        assert st_reb == 200 and res_reb["ok"] is True and res_reb["replayed"] is False
        r2 = res_reb["receipt"]["result_revision_id"]

        # Exact retry of rebased bytes is idempotent (replayed=True).
        st_reb2, res_reb2 = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=rebased_cmd,
            headers=ctx_a["headers"],
        )
        assert st_reb2 == 200 and res_reb2["replayed"] is True
        assert res_reb2["receipt"]["result_revision_id"] == r2

        # Important gap: because expected_revision_id is hashed into canonical intent, replaying
        # the original R0 bytes with the same operation_id NOW returns 409 intent_conflict!
        st_old_replay, res_old_replay = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=stale_cmd,
            headers=ctx_a["headers"],
        )
        assert st_old_replay == 409 and res_old_replay["error"] == "intent_conflict"

        snap_final_a = _read_branch_snapshot(db, fork_id)
        assert snap_final_a["head_id"] == r2
        assert snap_final_a["paid_cents"] == 8635 + 1723
        assert snap_final_a["expense_count"] == 2
        assert snap_final_a["day1_first_activity"]["title"] == "拙政园早场游览"
        assert snap_final_a["receipt_count"] == 1
        assert snap_final_a["outbound_count"] == 0
        # Main branch & Trip 2 untouched
        assert _read_branch_snapshot(db, seed["trip1_main_branch"])["paid_cents"] == 8635
        assert _read_branch_snapshot(db, seed["trip2_main_branch"])["paid_cents"] == 5500
    finally:
        ctx_a["mgr"].stop()

    # ------------------------------------------------------------------
    # Order B: Mobile delivers expense.create FIRST -> Desktop edits stale R0 -> refresh
    # ------------------------------------------------------------------
    ctx_b = _setup_enabled_source_and_mobile(tmp_path, label="s1-order-b", monkeypatch=monkeypatch)
    try:
        db = ctx_b["db_path"]
        seed = ctx_b["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]

        # 1. Mobile delivers offline expense.create at R0 -> commits R1 (10358 cents, 1 receipt).
        mob_cmd = _make_expense_create_bytes(
            dataset_id=ctx_b["dataset_id"],
            source_device_id=ctx_b["source_device_id"],
            operation_id="op-s1b-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s1b-mob-1",
            expected_revision_id=r0,
            amount_cents=1723,
            title="手机离线新增船票",
        )
        st_m, res_m = pinned_https_request(
            ctx_b["host"],
            ctx_b["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_b["pin"],
            raw_body=mob_cmd,
            headers=ctx_b["headers"],
        )
        assert st_m == 200 and res_m["ok"] is True
        r1 = res_m["receipt"]["result_revision_id"]

        # Mobile exact-bytes retry -> replayed=True, no duplicate expense or version.
        st_m_retry, res_m_retry = pinned_https_request(
            ctx_b["host"],
            ctx_b["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_b["pin"],
            raw_body=mob_cmd,
            headers=ctx_b["headers"],
        )
        assert st_m_retry == 200 and res_m_retry["replayed"] is True
        assert res_m_retry["receipt"]["result_revision_id"] == r1

        # 2. Desktop (holding stale R0) submits itinerary edit -> 409 Conflict!
        st_d_stale, body_d_stale = _desktop_edit_day1_activity(
            db,
            version_id=r0,
            activity_id=seed["day1_activity_id"],
            new_title="拙政园早场游览",
            new_notes="桌面在旧基线提交改行程",
        )
        assert st_d_stale == 409
        assert body_d_stale["error"]["code"] == "CONFLICT"

        # Stale desktop retry remains 409 with zero extra writes.
        st_d_stale2, _ = _desktop_edit_day1_activity(
            db,
            version_id=r0,
            activity_id=seed["day1_activity_id"],
            new_title="拙政园早场游览",
            new_notes="桌面在旧基线提交改行程",
        )
        assert st_d_stale2 == 409
        assert _read_branch_snapshot(db, fork_id)["head_id"] == r1

        # 3. Desktop refreshes to R1 and reapplies itinerary edit -> 200 (R2 preserves both).
        st_d_ok, body_d_ok = _desktop_edit_day1_activity(
            db,
            version_id=r1,
            activity_id=seed["day1_activity_id"],
            new_title="拙政园早场游览",
            new_notes="桌面刷新至新版本后改行程",
        )
        assert st_d_ok == 200, body_d_ok
        r2 = body_d_ok["version"]["id"]
        snap_final_b = _read_branch_snapshot(db, fork_id)
        assert snap_final_b["head_id"] == r2
        assert snap_final_b["paid_cents"] == 8635 + 1723
        assert snap_final_b["expense_count"] == 2
        assert snap_final_b["day1_first_activity"]["title"] == "拙政园早场游览"
        assert snap_final_b["receipt_count"] == 1
        assert snap_final_b["outbound_count"] == 0
    finally:
        ctx_b["mgr"].stop()


def test_scenario2_both_sides_create_different_expenses_both_orders_and_retries(
    tmp_path: Path, monkeypatch
):
    """Scenario 2: Desktop and Mobile each add a DIFFERENT expense offline on the same branch."""
    # ------------------------------------------------------------------
    # Order A: Desktop adds expense 32.00 FIRST -> Mobile pushes disjoint expense 45.00 on stale R0
    # ------------------------------------------------------------------
    ctx_a = _setup_enabled_source_and_mobile(tmp_path, label="s2-order-a", monkeypatch=monkeypatch)
    try:
        db = ctx_a["db_path"]
        seed = ctx_a["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]

        # 1. Desktop adds 32.00 (3200 cents) -> R1 (0 outbound rows; no desktop->mobile create).
        st_d1, body_d1 = _desktop_create_expense(
            db,
            version_id=r0,
            title="桌面离线新增早餐",
            amount="32.00",
            category="meal",
            request_id="req-desk-s2a",
        )
        assert st_d1 == 200, body_d1
        r1 = body_d1["version"]["id"]

        # Desktop retry with same R0 & same request_id is idempotent (routes_itinerary.py L827-828).
        st_d1_retry, body_d1_retry = _desktop_create_expense(
            db,
            version_id=r0,
            title="桌面离线新增早餐",
            amount="32.00",
            category="meal",
            request_id="req-desk-s2a",
        )
        assert st_d1_retry == 200 and body_d1_retry["version"]["id"] == r1
        snap_d1 = _read_branch_snapshot(db, fork_id)
        assert snap_d1["paid_cents"] == 8635 + 3200
        assert snap_d1["expense_count"] == 2
        assert snap_d1["receipt_count"] == 0
        assert snap_d1["outbound_count"] == 0

        # 2. Mobile delivers disjoint expense 45.00 built on R0 -> 409 baseline_conflict!
        stale_mob_cmd = _make_expense_create_bytes(
            dataset_id=ctx_a["dataset_id"],
            source_device_id=ctx_a["source_device_id"],
            operation_id="op-s2a-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s2a-mob-taxi",
            expected_revision_id=r0,
            amount_cents=4500,
            title="手机离线新增打车",
            category="transport",
        )
        st_m1, res_m1 = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=stale_mob_cmd,
            headers=ctx_a["headers"],
        )
        assert st_m1 == 409 and res_m1["error"] == "baseline_conflict"
        assert res_m1["current_revision_id"] == r1

        # Exact-bytes retry remains 409 baseline_conflict; zero writes.
        st_m1_retry, res_m1_retry = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=stale_mob_cmd,
            headers=ctx_a["headers"],
        )
        assert st_m1_retry == 409 and res_m1_retry["error"] == "baseline_conflict"
        assert _read_branch_snapshot(db, fork_id)["paid_cents"] == 8635 + 3200

        # 3. Mobile reads read-only expense-snapshot (sees desktop's 3200 expense) & rebases to R1.
        st_snap, snap_res = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=ctx_a["pin"],
            headers=ctx_a["headers"],
        )
        assert st_snap == 200 and snap_res["ok"] is True
        assert snap_res["snapshot"]["revision_id"] == r1
        assert snap_res["snapshot"]["ledger_summary"]["paid_cents"] == 8635 + 3200

        rebased_mob_cmd = _make_expense_create_bytes(
            dataset_id=ctx_a["dataset_id"],
            source_device_id=ctx_a["source_device_id"],
            operation_id="op-s2a-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s2a-mob-taxi",
            expected_revision_id=r1,
            amount_cents=4500,
            title="手机离线新增打车",
            category="transport",
        )
        st_reb, res_reb = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=rebased_mob_cmd,
            headers=ctx_a["headers"],
        )
        assert st_reb == 200 and res_reb["ok"] is True
        r2 = res_reb["receipt"]["result_revision_id"]
        st_reb2, res_reb2 = pinned_https_request(
            ctx_a["host"],
            ctx_a["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_a["pin"],
            raw_body=rebased_mob_cmd,
            headers=ctx_a["headers"],
        )
        assert st_reb2 == 200 and res_reb2["replayed"] is True

        snap_final_a = _read_branch_snapshot(db, fork_id)
        assert snap_final_a["head_id"] == r2
        assert snap_final_a["expense_count"] == 3
        assert snap_final_a["paid_cents"] == 8635 + 3200 + 4500
        assert snap_final_a["receipt_count"] == 1
        assert snap_final_a["outbound_count"] == 0
    finally:
        ctx_a["mgr"].stop()

    # ------------------------------------------------------------------
    # Order B: Mobile adds 45.00 FIRST -> Desktop adds 32.00 on stale R0 -> refresh to R1
    # ------------------------------------------------------------------
    ctx_b = _setup_enabled_source_and_mobile(tmp_path, label="s2-order-b", monkeypatch=monkeypatch)
    try:
        db = ctx_b["db_path"]
        seed = ctx_b["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]

        # 1. Mobile commits 45.00 at R0 -> R1 (13135 cents, 1 receipt).
        mob_cmd = _make_expense_create_bytes(
            dataset_id=ctx_b["dataset_id"],
            source_device_id=ctx_b["source_device_id"],
            operation_id="op-s2b-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s2b-mob-taxi",
            expected_revision_id=r0,
            amount_cents=4500,
            title="手机离线新增打车",
            category="transport",
        )
        st_m, res_m = pinned_https_request(
            ctx_b["host"],
            ctx_b["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_b["pin"],
            raw_body=mob_cmd,
            headers=ctx_b["headers"],
        )
        assert st_m == 200 and res_m["ok"] is True
        r1 = res_m["receipt"]["result_revision_id"]
        st_m2, res_m2 = pinned_https_request(
            ctx_b["host"],
            ctx_b["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx_b["pin"],
            raw_body=mob_cmd,
            headers=ctx_b["headers"],
        )
        assert st_m2 == 200 and res_m2["replayed"] is True

        # 2. Desktop submits disjoint 32.00 on stale R0 -> 409 Conflict!
        st_d_stale, body_d_stale = _desktop_create_expense(
            db,
            version_id=r0,
            title="桌面离线新增早餐",
            amount="32.00",
            category="meal",
            request_id="req-desk-s2b",
        )
        assert st_d_stale == 409 and body_d_stale["error"]["code"] == "CONFLICT"

        # Stale retry stays 409.
        st_d_stale2, _ = _desktop_create_expense(
            db,
            version_id=r0,
            title="桌面离线新增早餐",
            amount="32.00",
            category="meal",
            request_id="req-desk-s2b",
        )
        assert st_d_stale2 == 409
        assert _read_branch_snapshot(db, fork_id)["paid_cents"] == 8635 + 4500

        # 3. Desktop refreshes to R1 and commits 32.00 -> R2 (16335 cents, 0 outbox!).
        st_d_ok, body_d_ok = _desktop_create_expense(
            db,
            version_id=r1,
            title="桌面离线新增早餐",
            amount="32.00",
            category="meal",
            request_id="req-desk-s2b",
        )
        assert st_d_ok == 200, body_d_ok
        r2 = body_d_ok["version"]["id"]
        snap_final_b = _read_branch_snapshot(db, fork_id)
        assert snap_final_b["head_id"] == r2
        assert snap_final_b["expense_count"] == 3
        assert snap_final_b["paid_cents"] == 8635 + 4500 + 3200
        assert snap_final_b["receipt_count"] == 1
        assert snap_final_b["outbound_count"] == 0
    finally:
        ctx_b["mgr"].stop()


def test_scenario3_same_expense_amount_divergence_real_missing_and_contract_eval(
    tmp_path: Path, monkeypatch
):
    """Scenario 3: Both sides edit the SAME expense to DIFFERENT amounts (21.50 vs 19.80)."""
    ctx = _setup_enabled_source_and_mobile(tmp_path, label="s3-same-exp", monkeypatch=monkeypatch)
    try:
        db = ctx["db_path"]
        seed = ctx["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]
        dataset_id = ctx["dataset_id"]

        # Establish shared baseline R_shared: mobile creates exp-shared (1723 cents) on desktop.
        shared_create_cmd = _make_expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=ctx["source_device_id"],
            operation_id="op-s3-shared-create",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s3-shared",
            expected_revision_id=r0,
            amount_cents=1723,
            title="共同起点园林船票",
            category="transport",
            notes="shared-baseline",
        )
        st_c, res_c = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx["pin"],
            raw_body=shared_create_cmd,
            headers=ctx["headers"],
        )
        assert st_c == 200 and res_c["ok"] is True
        r_shared = res_c["receipt"]["result_revision_id"]

        # ------------------------------------------------------------------
        # Missing real entrypoint probes (explicitly documented for Roadmap Item 14)
        # ------------------------------------------------------------------
        # (a) There is NO Mobile->Desktop /exchange/expense-patch upload endpoint on LAN server.
        hypothetical_mob_patch = {
            "profile": "p1-host-control-1",
            "kind": "expense.patch",
            "operation": {
                "dataset_id": dataset_id,
                "source_device_id": ctx["source_device_id"],
                "operation_id": "op-s3-mob-patch-1980",
            },
            "target": {
                "travel_id": seed["trip1_id"],
                "branch_id": fork_id,
                "entity_id": "exp-s3-shared",
            },
            "expected_revision_id": r_shared,
            "source_revision_id": "m-rev-local-edit-2",
            "patch": {"amount_cents": 1980},
        }
        st_missing, body_missing = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-patch",
            expected_cert_sha256=ctx["pin"],
            body=hypothetical_mob_patch,
            headers=ctx["headers"],
        )
        assert st_missing == 404 and body_missing["error"] == "not_found"

        # (b) Misusing /exchange/expense-create for mobile's 1980 edit fails closed:
        #     new operation_id -> 409 entity_exists; same operation_id -> 409 intent_conflict.
        st_ee, body_ee = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx["pin"],
            raw_body=_make_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=ctx["source_device_id"],
                operation_id="op-s3-mob-misuse-new-key",
                travel_id=seed["trip1_id"],
                branch_id=fork_id,
                entity_id="exp-s3-shared",
                expected_revision_id=r_shared,
                amount_cents=1980,
                title="共同起点园林船票",
                notes="shared-baseline",
            ),
            headers=ctx["headers"],
        )
        assert st_ee == 409 and body_ee["error"] == "entity_exists"

        st_ic, body_ic = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx["pin"],
            raw_body=_make_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=ctx["source_device_id"],
                operation_id="op-s3-shared-create",
                travel_id=seed["trip1_id"],
                branch_id=fork_id,
                entity_id="exp-s3-shared",
                expected_revision_id=r0,
                amount_cents=1980,
                title="共同起点园林船票",
                notes="shared-baseline",
            ),
            headers=ctx["headers"],
        )
        assert st_ic == 409 and body_ic["error"] == "intent_conflict"

        # (c) Editing a desktop-originated expense (seed-base-exp-1) produces ZERO outbound patches!
        st_desk_orig, body_desk_orig = _desktop_put_expense(
            db,
            version_id=r_shared,
            expense_id=seed["base_expense_id"],
            title="共同起点虚构门票",
            amount="90.00",
            category="ticket",
        )
        assert st_desk_orig == 200, body_desk_orig
        r_after_base_edit = body_desk_orig["version"]["id"]
        assert _read_branch_snapshot(db, fork_id)["outbound_count"] == 0

        # ------------------------------------------------------------------
        # Order A (Real Desktop PUT -> Real pull -> Reference mobile receiver holding local 1980)
        # ------------------------------------------------------------------
        # Desktop edits shared mobile-originated expense 17.23 -> 21.50 (2150 cents) on latest head.
        st_dp, body_dp = _desktop_put_expense(
            db,
            version_id=r_after_base_edit,
            expense_id="exp-s3-shared",
            title="共同起点园林船票",
            amount="21.50",
            category="transport",
            notes="shared-baseline",
        )
        assert st_dp == 200, body_dp
        r_desk_patch = body_dp["version"]["id"]
        snap_before_pull = _read_branch_snapshot(db, fork_id)
        assert snap_before_pull["expenses_by_id"]["exp-s3-shared"] == 2150
        assert snap_before_pull["outbound_count"] == 1
        assert snap_before_pull["outbound"][0]["delivery_state"] == "unsent"
        assert snap_before_pull["outbound"][0]["expected_revision_id"] == r_after_base_edit
        assert snap_before_pull["outbound"][0]["source_revision_id"] == r_desk_patch

        # Seed reference mobile SQLite state (contracts/expense-patch-candidate.2) where user
        # already edited exp-s3-shared offline to 1980 cents (pending local op).
        mob_db = tmp_path / "s3-mobile-ref.sqlite"
        _seed_ref_replica(
            mob_db,
            dataset_id=dataset_id,
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            local_revision_id="m-rev-local-edit-2",
            synced_desktop_revision_id=r_after_base_edit,
            amount_cents=1980,
            pending_operations=[
                {
                    "operation_id": "op-mob-local-edit-1980",
                    "entity_id": "exp-s3-shared",
                    "delivery_state": "unsent",
                    "raw_intent_json": json.dumps({"amount_cents": 1980}),
                }
            ],
        )
        mob_scope = PatchScope(
            dataset_id=dataset_id,
            authorized_devices=frozenset({"desktop-device-1"}),
            authorized_targets=frozenset({(seed["trip1_id"], fork_id)}),
        )

        # Pull desktop patch + apply on reference mobile + confirm back to desktop -> retry twice!
        for _attempt in range(2):
            st_pl, pull_res = pinned_https_request(
                ctx["host"],
                ctx["port"],
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=ctx["pin"],
                body={},
                headers=ctx["headers"],
            )
            assert st_pl == 200 and len(pull_res["items"]) == 1
            pulled = pull_res["items"][0]
            raw_cmd = pulled["raw_command_json"].encode("utf-8")

            mob_reply = apply_desktop_patch(mob_db, raw_cmd, scope=mob_scope)
            assert mob_reply == {
                "ok": False,
                "error": "local_pending_conflict",
                "pending_operation_id": "op-mob-local-edit-1980",
            }
            # Mobile local ledger (1980), revision, and pending op MUST stay intact.
            with closing(sqlite3.connect(mob_db)) as mconn:
                m_amt = mconn.execute(
                    "SELECT amount_cents FROM expenses WHERE entity_id = 'exp-s3-shared'"
                ).fetchone()[0]
                m_rcpts = mconn.execute("SELECT COUNT(*) FROM received_receipts").fetchone()[0]
            assert m_amt == 1980 and m_rcpts == 0

            # Real LAN gap: /exchange/expense-patch/confirm requires receipt.operation, so a
            # mobile local_pending_conflict reply (which intentionally carries NO receipt) gets
            # HTTP 400 invalid_response and desktop outbox stays stuck at last_error='in_flight'!
            st_cf, cf_res = pinned_https_request(
                ctx["host"],
                ctx["port"],
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=ctx["pin"],
                body={
                    "dataset_id": pulled["dataset_id"],
                    "source_device_id": pulled["source_device_id"],
                    "operation_id": pulled["operation_id"],
                    **mob_reply,
                },
                headers=ctx["headers"],
            )
            assert st_cf == 400 and cf_res["error"] == "invalid_response"
            assert cf_res["confirmed"] is False

            snap_desk_lan = _read_branch_snapshot(db, fork_id)
            assert snap_desk_lan["expenses_by_id"]["exp-s3-shared"] == 2150
            assert snap_desk_lan["outbound"][0]["delivery_state"] == "verification_pending"
            assert snap_desk_lan["outbound"][0]["last_error"] == "in_flight"

        # Contrast with service-layer consume_outbound_receipt(), which DOES record
        # last_error='local_pending_conflict' while preserving verification_pending:
        async def _consume_service_conflict() -> dict[str, Any]:
            from app.services.exchange_outbox import consume_outbound_receipt

            conn = await create_connection(db)
            try:
                return await consume_outbound_receipt(
                    SessionStore(conn),
                    dataset_id=pulled["dataset_id"],
                    source_device_id=pulled["source_device_id"],
                    operation_id=pulled["operation_id"],
                    raw_response=mob_reply,
                )
            finally:
                await conn.close()

        svc_cf = asyncio.run(_consume_service_conflict())
        assert svc_cf["ok"] is False and svc_cf["confirmed"] is False
        assert svc_cf["error"] == "local_pending_conflict"
        snap_desk_svc = _read_branch_snapshot(db, fork_id)
        assert snap_desk_svc["outbound"][0]["delivery_state"] == "verification_pending"
        assert snap_desk_svc["outbound"][0]["last_error"] == "local_pending_conflict"

        # ------------------------------------------------------------------
        # Order B (Contract-sample standalone evaluation via expense-patch-candidate.2):
        # Evaluate hypothetical symmetric Mobile->Desktop patch arrival before & after desktop edit,
        # PLUS whole-branch local_pending_conflict over-blocking on an unrelated pending op.
        # ------------------------------------------------------------------
        # B1: Mobile 1980 arrives FIRST at R_shared (no desktop edit yet) -> commits 1980;
        #     subsequent desktop 2150 based on stale R_shared -> baseline_conflict!
        sim_b1 = tmp_path / "s3-contract-b1.sqlite"
        _seed_ref_replica(
            sim_b1,
            dataset_id=dataset_id,
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            local_revision_id="d-rev-1",
            synced_desktop_revision_id=r_shared,
            amount_cents=1723,
        )
        sym_scope = PatchScope(
            dataset_id=dataset_id,
            authorized_devices=frozenset({ctx["source_device_id"], "desktop-device-1"}),
            authorized_targets=frozenset({(seed["trip1_id"], fork_id)}),
        )
        mob_patch_raw = json.dumps(hypothetical_mob_patch, ensure_ascii=False).encode("utf-8")
        res_b1_m = apply_desktop_patch(sim_b1, mob_patch_raw, scope=sym_scope)
        assert res_b1_m["ok"] is True and res_b1_m["replayed"] is False
        assert res_b1_m["receipt"]["synced_desktop_revision_id"] == "m-rev-local-edit-2"
        # Retry of committed mobile patch is idempotent.
        res_b1_m_retry = apply_desktop_patch(sim_b1, mob_patch_raw, scope=sym_scope)
        assert res_b1_m_retry["ok"] is True and res_b1_m_retry["replayed"] is True

        # Now desktop's offline 2150 patch (built on stale R_shared) arrives -> baseline_conflict!
        stale_desk_patch = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.patch",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": "desktop-device-1",
                    "operation_id": "op-sim-desk-2150",
                },
                "target": {
                    "travel_id": seed["trip1_id"],
                    "branch_id": fork_id,
                    "entity_id": "exp-s3-shared",
                },
                "expected_revision_id": r_shared,
                "source_revision_id": "d-rev-2150",
                "patch": {"amount_cents": 2150},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        res_b1_d = apply_desktop_patch(sim_b1, stale_desk_patch, scope=sym_scope)
        assert res_b1_d["ok"] is False and res_b1_d["error"] == "baseline_conflict"
        assert res_b1_d["current_synced_revision_id"] == "m-rev-local-edit-2"

        # B2: Desktop 2150 arrives FIRST -> commits 2150; subsequent Mobile 1980 on stale R_shared
        #     -> baseline_conflict (retry stays rejected, zero overwrite)!
        sim_b2 = tmp_path / "s3-contract-b2.sqlite"
        _seed_ref_replica(
            sim_b2,
            dataset_id=dataset_id,
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            local_revision_id="d-rev-1",
            synced_desktop_revision_id=r_shared,
            amount_cents=1723,
        )
        res_b2_d = apply_desktop_patch(sim_b2, stale_desk_patch, scope=sym_scope)
        assert res_b2_d["ok"] is True
        res_b2_m = apply_desktop_patch(sim_b2, mob_patch_raw, scope=sym_scope)
        assert res_b2_m["ok"] is False and res_b2_m["error"] == "baseline_conflict"
        res_b2_m_retry = apply_desktop_patch(sim_b2, mob_patch_raw, scope=sym_scope)
        assert res_b2_m_retry["ok"] is False and res_b2_m_retry["error"] == "baseline_conflict"

        # B3 (Scope gap): Unrelated pending op on exp-other STILL blocks patch for exp-s3-shared!
        sim_b3 = tmp_path / "s3-contract-branch-overblock.sqlite"
        _seed_ref_replica(
            sim_b3,
            dataset_id=dataset_id,
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            local_revision_id="m-rev-1",
            synced_desktop_revision_id=r_shared,
            amount_cents=1723,
            pending_operations=[
                {
                    "operation_id": "op-mob-unrelated-create",
                    "entity_id": "exp-completely-different",
                    "delivery_state": "unsent",
                    "raw_intent_json": json.dumps({"amount_cents": 900}),
                }
            ],
        )
        res_b3 = apply_desktop_patch(sim_b3, stale_desk_patch, scope=sym_scope)
        assert res_b3 == {
            "ok": False,
            "error": "local_pending_conflict",
            "pending_operation_id": "op-mob-unrelated-create",
        }

        # Untouched main branch and Trip 2 invariant.
        assert _read_branch_snapshot(db, seed["trip1_main_branch"])["paid_cents"] == 8635
        assert _read_branch_snapshot(db, seed["trip2_main_branch"])["paid_cents"] == 5500
    finally:
        ctx["mgr"].stop()


def test_default_permissions_visibility_and_non_amount_edit_gaps(tmp_path: Path, monkeypatch):
    """Verify two concrete visibility/outbox gaps affecting safe offline merge decisions."""
    ctx = _setup_enabled_source_and_mobile(
        tmp_path, label="s4-gaps", monkeypatch=monkeypatch, read_snapshots=False
    )
    try:
        db = ctx["db_path"]
        seed = ctx["seed"]
        r0 = seed["trip1_fork_head"]
        fork_id = seed["trip1_fork_branch"]
        dataset_id = ctx["dataset_id"]

        # 1. Under default permissions (both read snapshots OFF), mobile cannot inspect what
        #    changed between R0 and R1 after baseline_conflict!
        st_d, body_d = _desktop_edit_day1_activity(
            db,
            version_id=r0,
            activity_id=seed["day1_activity_id"],
            new_title="默认权限下桌面改行程",
            new_notes="仅改行程未改账本",
        )
        assert st_d == 200
        r1 = body_d["version"]["id"]

        stale_cmd = _make_expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=ctx["source_device_id"],
            operation_id="op-s4-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s4-mob-1",
            expected_revision_id=r0,
            amount_cents=1200,
            title="默认权限下离线新增",
        )
        st_m, res_m = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx["pin"],
            raw_body=stale_cmd,
            headers=ctx["headers"],
        )
        assert st_m == 409 and res_m["error"] == "baseline_conflict"
        assert res_m["current_revision_id"] == r1

        st_exp_snap, _ = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=ctx["pin"],
            headers=ctx["headers"],
        )
        st_itin_snap, _ = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=ctx["pin"],
            headers=ctx["headers"],
        )
        assert st_exp_snap == 403 and st_itin_snap == 403

        # 2. If desktop edits BOTH title/notes AND amount of a mobile-originated expense,
        #    is_amount_only_expense_edit() is False -> desktop commits with ZERO outbound patch!
        rebased_cmd = _make_expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=ctx["source_device_id"],
            operation_id="op-s4-mob-1",
            travel_id=seed["trip1_id"],
            branch_id=fork_id,
            entity_id="exp-s4-mob-1",
            expected_revision_id=r1,
            amount_cents=1200,
            title="默认权限下离线新增",
            notes="orig-note",
        )
        st_ok, res_ok = pinned_https_request(
            ctx["host"],
            ctx["port"],
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=ctx["pin"],
            raw_body=rebased_cmd,
            headers=ctx["headers"],
        )
        assert st_ok == 200 and res_ok["ok"] is True
        r2 = res_ok["receipt"]["result_revision_id"]

        st_non_amt, body_non_amt = _desktop_put_expense(
            db,
            version_id=r2,
            expense_id="exp-s4-mob-1",
            title="桌面改了标题和金额",
            amount="18.00",
            category="transport",
            notes="changed-note",
        )
        assert st_non_amt == 200, body_non_amt
        snap_after = _read_branch_snapshot(db, fork_id)
        assert snap_after["expenses_by_id"]["exp-s4-mob-1"] == 1800
        assert snap_after["outbound_count"] == 0
    finally:
        ctx["mgr"].stop()
