"""Roadmap Item 12 verification: distinguish revoked-undeliverable vs offline-deliverable.

Verifies on BOTH an explicitly-enabled normal-application temporary DB and an isolated handoff DB:
1. Mobile creates expense -> desktop edits -> offline authorized device sees `deliverable`
   (deliverable upon reconnect), and confirmed edits remain in `confirmed` history.
2. Revoking the device immediately reclassifies its pre-revoke queued corrections as
   `undeliverable_revoked` (`before_revoke`) while preserving ledger, receipts, and confirmed
   correction history, and leaving another active offline device's corrections `deliverable`.
3. Subsequent desktop edits to the revoked device's expense enqueue new corrections classified as
   `undeliverable_revoked` (`after_revoke`).
4. Stopping and restarting the pairing/sync server preserves exact classification from SQLite.
5. Revoked device cannot pull (403 `device_revoked`); active offline device reconnects and pulls
   ONLY its own corrections; newly paired device cannot claim the revoked device's business
   source ID (409 `source_device_already_bound`) and receives ZERO of the revoked device's
   corrections when authorized with its own source ID.
6. Rebound active device corrections are classified as `undeliverable_ungranted` (not revoked),
   and legacy ambiguous/unmapped records are preserved and honestly surfaced as `unknown_origin`.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
import subprocess
import sys
import time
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

from desktop.lan_pairing import (  # noqa: E402
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)
from desktop.sync_database import enable_source_sync  # noqa: E402

HANDOFF_SCRIPT = REPO_ROOT / "backend" / "scripts" / "exchange_trip_handoff.py"

CANONICAL_PROFILE = "p1-host-intent-c14n-1"
CONTROL_PROFILE = "p1-host-control-1"


# ---------------------------------------------------------------------------
# Normal-app fixture & HTTP helpers
# ---------------------------------------------------------------------------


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


def _create_normal_app_db(db_path: Path) -> dict[str, str]:
    async def _seed() -> dict[str, str]:
        async with _open_normal_app_client(db_path) as client:
            sess = await client.post("/api/sessions", json={"title": "虚构苏州两日游"})
            assert sess.status_code == 200, sess.text
            s_data = sess.json()
            sid = s_data["session"]["id"]
            bid = s_data["branches"][0]["id"]
            chat = await client.post(
                "/api/chat",
                json={"session_id": sid, "branch_id": bid, "message": "规划苏州两日游"},
            )
            assert chat.status_code == 200, chat.text
            v1 = chat.json()["version_id"]
            exp = await client.post(
                f"/api/versions/{v1}/expenses",
                json={
                    "title": "高铁票",
                    "amount": "50.00",
                    "category": "transport",
                    "notes": "桌面初始消费",
                    "request_id": "item12-init-1",
                },
            )
            assert exp.status_code == 200, exp.text
            v2 = exp.json()["version"]["id"]
            return {
                "travel_id": sid,
                "branch_id": bid,
                "head_revision_id": v2,
            }

    return asyncio.run(_seed())


def _desktop_put_expense(
    db_path: Path,
    *,
    version_id: str,
    expense_id: str,
    title: str,
    amount: str,
    category: str = "meal",
    notes: str = "",
) -> str:
    async def _run() -> str:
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
            assert resp.status_code == 200, resp.text
            return str(resp.json()["version"]["id"])

    return asyncio.run(_run())


def _init_handoff_trip(work_dir: Path) -> dict[str, Any]:
    ctx_path = work_dir / "context.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "init-trip",
            "--work-dir",
            str(work_dir),
            "--context-out",
            str(ctx_path),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    return json.loads(ctx_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Pairing, control, and mobile HTTPS helpers
# ---------------------------------------------------------------------------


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
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _pair_device(
    state_dir: Path,
    *,
    host: str,
    port: int,
    pin: str,
    device_id: str,
    device_name: str,
) -> dict[str, str]:
    st_o, opened = _control_call(state_dir, "POST", "/control/pairing/open", {"ttl_seconds": 120})
    assert st_o == 200 and opened["ok"] is True
    sess = opened["pairing_session"]
    client_nonce = f"nonce-{device_id}"
    st_r, req = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/request",
        expected_cert_sha256=pin,
        body={
            "pairing_session_id": sess["pairing_session_id"],
            "pairing_code": sess["pairing_code"],
            "device_id": device_id,
            "device_name": device_name,
            "client_nonce": client_nonce,
        },
    )
    assert st_r == 200 and req["ok"] is True
    sas = compute_sas_code(
        pairing_code=sess["pairing_code"],
        cert_sha256=pin,
        pairing_session_id=sess["pairing_session_id"],
        device_id=device_id,
        client_nonce=client_nonce,
        server_nonce=req["server_nonce"],
    )
    st_a, app_res = _control_call(
        state_dir,
        "POST",
        "/control/pairing/approve",
        {"request_id": req["request_id"], "sas_code": sas},
    )
    assert st_a == 200 and app_res["ok"] is True
    st_c, comp = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/complete",
        expected_cert_sha256=pin,
        body={
            "request_id": req["request_id"],
            "device_id": device_id,
            "client_nonce": client_nonce,
            "sas_code": sas,
        },
    )
    assert st_c == 200 and comp["ok"] is True
    return {
        "device_id": device_id,
        "token": str(comp["device_token"]),
    }


def _bind_device(
    state_dir: Path,
    *,
    device_id: str,
    dataset_id: str,
    source_device_id: str,
    travel_id: str,
    branch_id: str,
) -> tuple[int, dict[str, Any]]:
    return _control_call(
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
        },
    )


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
    category: str = "meal",
    notes: str = "手机离线记账",
) -> bytes:
    payload = {
        "profile": CONTROL_PROFILE,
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
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _confirm_payload(
    item: dict[str, Any], *, mobile_rev: str, travel_id: str, branch_id: str
) -> dict[str, Any]:
    return {
        "ok": True,
        "replayed": False,
        "state": "committed",
        "receipt": {
            "operation": {
                "dataset_id": item["dataset_id"],
                "source_device_id": item["source_device_id"],
                "operation_id": item["operation_id"],
            },
            "kind": "expense.patch",
            "canonical_profile": CANONICAL_PROFILE,
            "intent_sha256": item["intent_sha256"],
            "effect": "changed",
            "result_revision_id": mobile_rev,
            "synced_desktop_revision_id": item["source_revision_id"],
            "travel_id": travel_id,
            "branch_id": branch_id,
            "entity_id": item["entity_id"],
            "origin_direction": "received",
        },
    }


def _read_ledger_and_receipts(db_path: Path, branch_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        head = db.execute(
            "SELECT v.id, p.itinerary FROM versions v JOIN plans p ON p.version_id = v.id "
            "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
        assert head is not None
        expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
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
                "SELECT operation_id, entity_id, delivery_state, origin_source_device_id "
                "FROM exchange_outbound_operations WHERE branch_id = ? "
                "ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        return {
            "head_revision_id": str(head["id"]),
            "expenses": {str(e["id"]): int(e["amount_cents"]) for e in expenses},
            "total_cents": sum(int(e["amount_cents"]) for e in expenses),
            "receipts": receipts,
            "outbound": outbound,
        }


# ---------------------------------------------------------------------------
# Test 1: Explicitly-enabled normal-application temporary DB
# ---------------------------------------------------------------------------


def test_normal_source_db_revoke_outbox_classification_restart_and_new_device_isolation(
    tmp_path: Path,
):
    """Full Item 12 flow on an explicitly-enabled normal-app temporary DB."""
    source_db = tmp_path / "source-app" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    state_dir = tmp_path / "pairing-state"
    seed = _create_normal_app_db(source_db)
    travel_id = seed["travel_id"]
    branch_id = seed["branch_id"]

    enabled = enable_source_sync(source_db)
    assert enabled["status"] == "enabled"
    dataset_id = str(enabled["dataset_id"])

    srv1 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    info1 = srv1.start()
    try:
        host, port, pin = info1["lan_host"], info1["lan_port"], info1["cert_sha256"]

        # Pair & authorize Phone A (will be revoked) and Phone B (stays active but offline).
        dev_a = _pair_device(
            state_dir, host=host, port=port, pin=pin, device_id="paired-a", device_name="旧手机 A"
        )
        dev_b = _pair_device(
            state_dir, host=host, port=port, pin=pin, device_id="paired-b", device_name="在线手机 B"
        )
        hdr_a = {"Authorization": f"Bearer {dev_a['token']}", "X-Device-Id": dev_a["device_id"]}
        hdr_b = {"Authorization": f"Bearer {dev_b['token']}", "X-Device-Id": dev_b["device_id"]}

        st_ba, _ = _bind_device(
            state_dir,
            device_id="paired-a",
            dataset_id=dataset_id,
            source_device_id="biz-phone-a",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        st_bb, _ = _bind_device(
            state_dir,
            device_id="paired-b",
            dataset_id=dataset_id,
            source_device_id="biz-phone-b",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        assert st_ba == 200 and st_bb == 200

        # 1. Phone A creates exp-a-1 (17.23) -> desktop edits to 19.00 -> Phone A confirms!
        st_ca, res_ca = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="biz-phone-a",
                operation_id="op-create-a-1",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-a-1",
                expected_revision_id=seed["head_revision_id"],
                amount_cents=1723,
                title="平江路茶馆",
            ),
            headers=hdr_a,
        )
        assert st_ca == 200 and res_ca["ok"] is True
        v_a1 = res_ca["receipt"]["result_revision_id"]

        v_a2 = _desktop_put_expense(
            source_db,
            version_id=v_a1,
            expense_id="exp-a-1",
            title="平江路茶馆",
            amount="19.00",
            notes="手机离线记账",
        )
        st_pa1, pull_a1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            body={},
            headers=hdr_a,
        )
        assert st_pa1 == 200 and len(pull_a1["items"]) == 1
        op_a_confirmed = pull_a1["items"][0]["operation_id"]
        st_cfa1, cfa1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin,
            body=_confirm_payload(
                pull_a1["items"][0],
                mobile_rev="m-a-rev-1",
                travel_id=travel_id,
                branch_id=branch_id,
            ),
            headers=hdr_a,
        )
        assert st_cfa1 == 200 and cfa1["confirmed"] is True

        # 2. Desktop edits exp-a-1 again (19.00 -> 21.50) while Phone A is temporarily offline.
        v_a3 = _desktop_put_expense(
            source_db,
            version_id=v_a2,
            expense_id="exp-a-1",
            title="平江路茶馆",
            amount="21.50",
            notes="手机离线记账",
        )

        # 3. Phone B creates exp-b-1 (30.00) -> desktop edits to 33.50 while Phone B is offline.
        st_cb, res_cb = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="biz-phone-b",
                operation_id="op-create-b-1",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-b-1",
                expected_revision_id=v_a3,
                amount_cents=3000,
                title="园林门票",
            ),
            headers=hdr_b,
        )
        assert st_cb == 200 and res_cb["ok"] is True
        v_b1 = res_cb["receipt"]["result_revision_id"]

        v_b2 = _desktop_put_expense(
            source_db,
            version_id=v_b1,
            expense_id="exp-b-1",
            title="园林门票",
            amount="33.50",
            notes="手机离线记账",
        )

        # Both pending corrections are currently deliverable (both phones merely offline).
        st_s1, status1 = _control_call(state_dir, "GET", "/control/status")
        assert st_s1 == 200
        assert "outbound_corrections" not in status1
        assert status1["outbound_corrections_summary"]["deliverable"] == 2
        st_ob1, ob_resp1 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob1 == 200
        ob1 = ob_resp1["outbound_corrections"]
        assert ob1["summary"]["deliverable"] == 2
        assert ob1["summary"]["undeliverable_revoked"] == 0
        assert ob1["summary"]["confirmed"] == 1
        assert ob1["summary"]["unknown_origin"] == 0
        op_a_before_revoke = next(
            i["operation_id"]
            for i in ob1["items"]
            if i["entity_id"] == "exp-a-1" and i["classification"] == "deliverable"
        )
        op_b_offline = next(
            i["operation_id"]
            for i in ob1["items"]
            if i["entity_id"] == "exp-b-1" and i["classification"] == "deliverable"
        )

        # 4. Revoke Phone A -> pre-revoke queued patch becomes undeliverable_revoked;
        #    Phone B's offline patch stays deliverable; confirmed history stays confirmed!
        time.sleep(0.01)
        st_rev, rev_res = _control_call(
            state_dir, "POST", "/control/devices/revoke", {"device_id": "paired-a"}
        )
        assert st_rev == 200 and rev_res["revoked"] is True

        # 5. Desktop continues editing Phone A's expense AFTER revoke (21.50 -> 25.80).
        time.sleep(0.01)
        _desktop_put_expense(
            source_db,
            version_id=v_b2,
            expense_id="exp-a-1",
            title="平江路茶馆",
            amount="25.80",
            notes="手机离线记账",
        )

        st_s2, status2 = _control_call(state_dir, "GET", "/control/status")
        assert st_s2 == 200
        assert status2["outbound_corrections_summary"]["undeliverable_revoked"] == 2
        st_ob2, ob_resp2 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob2 == 200
        ob2 = ob_resp2["outbound_corrections"]
        assert ob2["summary"]["deliverable"] == 1
        assert ob2["summary"]["undeliverable_revoked"] == 2
        assert ob2["summary"]["undeliverable_revoked_before"] == 1
        assert ob2["summary"]["undeliverable_revoked_after"] == 1
        assert ob2["summary"]["confirmed"] == 1
        by_op2 = {i["operation_id"]: i for i in ob2["items"]}
        assert by_op2[op_a_confirmed]["classification"] == "confirmed"
        assert by_op2[op_a_confirmed]["target_device_status"] == "revoked"
        assert by_op2[op_a_before_revoke]["classification"] == "undeliverable_revoked"
        assert by_op2[op_a_before_revoke]["queued_timing"] == "before_revoke"
        assert by_op2[op_a_before_revoke]["target_device_id"] == "paired-a"
        assert by_op2[op_b_offline]["classification"] == "deliverable"
        assert by_op2[op_b_offline]["target_device_id"] == "paired-b"
        after_items = [
            i
            for i in ob2["items"]
            if i["classification"] == "undeliverable_revoked"
            and i["queued_timing"] == "after_revoke"
        ]
        assert len(after_items) == 1
        op_a_after_revoke = after_items[0]["operation_id"]
        assert after_items[0]["amount_cents"] == 2580
    finally:
        srv1.stop()

    # 6. Restart server on the same state_dir & source_db -> classifications persist accurately!
    srv2 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    info2 = srv2.start()
    try:
        host2, port2, pin2 = info2["lan_host"], info2["lan_port"], info2["cert_sha256"]
        st_s3, status3 = _control_call(state_dir, "GET", "/control/status")
        assert st_s3 == 200
        assert status3["outbound_corrections_summary"]["undeliverable_revoked"] == 2
        st_ob3, ob_resp3 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob3 == 200
        ob3 = ob_resp3["outbound_corrections"]
        assert ob3["summary"]["deliverable"] == 1
        assert ob3["summary"]["undeliverable_revoked"] == 2
        assert ob3["summary"]["undeliverable_revoked_before"] == 1
        assert ob3["summary"]["undeliverable_revoked_after"] == 1
        assert ob3["summary"]["confirmed"] == 1
        by_op3 = {i["operation_id"]: i for i in ob3["items"]}
        assert by_op3[op_a_confirmed]["classification"] == "confirmed"
        assert by_op3[op_a_before_revoke]["classification"] == "undeliverable_revoked"
        assert by_op3[op_a_before_revoke]["queued_timing"] == "before_revoke"
        assert by_op3[op_a_after_revoke]["classification"] == "undeliverable_revoked"
        assert by_op3[op_a_after_revoke]["queued_timing"] == "after_revoke"
        assert by_op3[op_b_offline]["classification"] == "deliverable"

        # 7. Revoked Phone A is rejected with 403 device_revoked.
        st_ra, res_ra = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_a,
        )
        assert st_ra == 403 and res_ra == {"ok": False, "error": "device_revoked"}

        # 8. Active offline Phone B reconnects and pulls ONLY its own correction (33.50),
        #    NEVER Phone A's revoked corrections!
        st_pb, pull_b = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_b,
        )
        assert st_pb == 200 and pull_b["ok"] is True
        assert [i["operation_id"] for i in pull_b["items"]] == [op_b_offline]
        assert json.loads(pull_b["items"][0]["raw_command_json"])["patch"]["amount_cents"] == 3350

        st_cfb, cfb = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin2,
            body=_confirm_payload(
                pull_b["items"][0],
                mobile_rev="m-b-rev-1",
                travel_id=travel_id,
                branch_id=branch_id,
            ),
            headers=hdr_b,
        )
        assert st_cfb == 200 and cfb["confirmed"] is True

        # 9. Pair a brand-new Phone C:
        #    (a) Cannot claim revoked Phone A's source ID (409 source_device_already_bound).
        #    (b) Authorized with its own source ID (`biz-phone-c`), receives ZERO old patches!
        dev_c = _pair_device(
            state_dir,
            host=host2,
            port=port2,
            pin=pin2,
            device_id="paired-c",
            device_name="新配对手机 C",
        )
        hdr_c = {"Authorization": f"Bearer {dev_c['token']}", "X-Device-Id": dev_c["device_id"]}

        st_hijack, hijack_res = _bind_device(
            state_dir,
            device_id="paired-c",
            dataset_id=dataset_id,
            source_device_id="biz-phone-a",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        assert st_hijack == 409 and hijack_res == {
            "ok": False,
            "error": "source_device_already_bound",
        }

        st_bc, _ = _bind_device(
            state_dir,
            device_id="paired-c",
            dataset_id=dataset_id,
            source_device_id="biz-phone-c",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        assert st_bc == 200

        st_pc, pull_c = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_c,
        )
        assert st_pc == 200 and pull_c == {"ok": True, "items": []}

        # Final status & ledger/receipt preservation check:
        st_s4, status4 = _control_call(state_dir, "GET", "/control/status")
        assert st_s4 == 200
        assert status4["outbound_corrections_summary"]["undeliverable_revoked"] == 2
        st_ob4, ob_resp4 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob4 == 200
        ob4 = ob_resp4["outbound_corrections"]
        assert ob4["summary"]["deliverable"] == 0
        assert ob4["summary"]["undeliverable_revoked"] == 2
        assert ob4["summary"]["confirmed"] == 2
        assert ob4["summary"]["unknown_origin"] == 0

        ledger = _read_ledger_and_receipts(source_db, branch_id)
        assert ledger["expenses"]["exp-a-1"] == 2580
        assert ledger["expenses"]["exp-b-1"] == 3350
        assert ledger["total_cents"] == 5000 + 2580 + 3350
        assert {r["operation_id"] for r in ledger["receipts"]} == {
            "op-create-a-1",
            "op-create-b-1",
        }
        assert len(ledger["outbound"]) == 4
    finally:
        srv2.stop()


# ---------------------------------------------------------------------------
# Test 2: Isolated handoff DB + rebound active device + unknown-origin legacy rows
# ---------------------------------------------------------------------------


def test_isolated_handoff_db_rebound_and_unknown_origin_legacy_records_preserved(tmp_path: Path):
    """Isolated handoff DB distinguishes revoked, rebound-ungranted, and unknown-origin rows."""
    trip_work = tmp_path / "isolated-trip"
    state_dir = tmp_path / "isolated-pairing"
    ctx = _init_handoff_trip(trip_work)
    trip_db = Path(ctx["database"])
    dataset_id = str(ctx["dataset_id"])
    travel_id = str(ctx["travel_id"])
    main_branch = str(ctx["branch_id"])
    fork_branch = str(ctx["fork_branch_id"])

    srv1 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info1 = srv1.start()
    try:
        host, port, pin = info1["lan_host"], info1["lan_port"], info1["cert_sha256"]
        dev_a = _pair_device(
            state_dir,
            host=host,
            port=port,
            pin=pin,
            device_id="iso-dev-a",
            device_name="隔离手机 A",
        )
        dev_d = _pair_device(
            state_dir,
            host=host,
            port=port,
            pin=pin,
            device_id="iso-dev-d",
            device_name="改绑手机 D",
        )
        hdr_a = {"Authorization": f"Bearer {dev_a['token']}", "X-Device-Id": dev_a["device_id"]}
        hdr_d = {"Authorization": f"Bearer {dev_d['token']}", "X-Device-Id": dev_d["device_id"]}

        assert (
            _bind_device(
                state_dir,
                device_id="iso-dev-a",
                dataset_id=dataset_id,
                source_device_id="iso-biz-a",
                travel_id=travel_id,
                branch_id=main_branch,
            )[0]
            == 200
        )
        assert (
            _bind_device(
                state_dir,
                device_id="iso-dev-d",
                dataset_id=dataset_id,
                source_device_id="iso-biz-d",
                travel_id=travel_id,
                branch_id=main_branch,
            )[0]
            == 200
        )

        # Device A & Device D each create one expense on main_branch, then desktop edits both.
        st_ca, res_ca = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="iso-biz-a",
                operation_id="op-iso-create-a",
                travel_id=travel_id,
                branch_id=main_branch,
                entity_id="iso-exp-a",
                expected_revision_id=ctx["current_revision_id"],
                amount_cents=1200,
                title="故宫冰棍",
            ),
            headers=hdr_a,
        )
        assert st_ca == 200
        v1 = res_ca["receipt"]["result_revision_id"]

        st_cd, res_cd = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="iso-biz-d",
                operation_id="op-iso-create-d",
                travel_id=travel_id,
                branch_id=main_branch,
                entity_id="iso-exp-d",
                expected_revision_id=v1,
                amount_cents=2500,
                title="景山门票",
            ),
            headers=hdr_d,
        )
        assert st_cd == 200
        v2 = res_cd["receipt"]["result_revision_id"]

        v3 = _desktop_put_expense(
            trip_db,
            version_id=v2,
            expense_id="iso-exp-a",
            title="故宫冰棍",
            amount="15.00",
            notes="手机离线记账",
        )
        v4 = _desktop_put_expense(
            trip_db,
            version_id=v3,
            expense_id="iso-exp-d",
            title="景山门票",
            amount="28.00",
            notes="手机离线记账",
        )

        # Revoke Device A, and REBIND Device D to fork_branch (Device D remains active!).
        time.sleep(0.01)
        assert (
            _control_call(state_dir, "POST", "/control/devices/revoke", {"device_id": "iso-dev-a"})[
                0
            ]
            == 200
        )
        assert (
            _bind_device(
                state_dir,
                device_id="iso-dev-d",
                dataset_id=dataset_id,
                source_device_id="iso-biz-d",
                travel_id=travel_id,
                branch_id=fork_branch,
            )[0]
            == 200
        )

        # Inject two legacy unknown-origin outbound rows:
        # (1) Partially populated origin columns -> origin_unverifiable
        # (2) Valid birth receipt from an unmapped legacy device -> device_mapping_unknown
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute(
                "INSERT INTO exchange_outbound_operations("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, raw_command_json, expected_revision_id, "
                "source_revision_id, session_id, branch_id, entity_id, "
                "origin_dataset_id, origin_source_device_id, origin_operation_id, "
                "delivery_state, created_at, updated_at"
                ") VALUES (?, 'desktop-device-1', 'op-legacy-partial', 'expense.patch', ?, "
                "'deadbeef', '{}', '{\"patch\":{\"amount_cents\":999}}', ?, ?, ?, ?, 'iso-exp-a', "
                "?, NULL, NULL, 'unsent', '2026-12-01T00:00:00+00:00', "
                "'2026-12-01T00:00:00+00:00')",
                (dataset_id, CANONICAL_PROFILE, v2, v3, travel_id, main_branch, dataset_id),
            )
            # Add a receipt + outbound row for an unmapped legacy device never in pairing.sqlite.
            db.execute(
                "INSERT INTO exchange_operation_receipts("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, effect, result_version_id, "
                "session_id, branch_id, entity_id, origin_direction, committed_at"
                ") VALUES (?, 'legacy-ghost-phone', 'op-ghost-create', 'expense.create', ?, "
                "'cafebabe', '{}', 'created', ?, ?, ?, 'legacy-ghost-exp', 'received', "
                "'2026-12-01T00:00:00+00:00')",
                (dataset_id, CANONICAL_PROFILE, v4, travel_id, main_branch),
            )
            # Inject 'legacy-ghost-exp' into v4 plan so birth-version check uniquely resolves it.
            itin_v4 = json.loads(
                db.execute("SELECT itinerary FROM plans WHERE version_id = ?", (v4,)).fetchone()[0]
            )
            itin_v4["expenses"].append(
                {
                    "id": "legacy-ghost-exp",
                    "title": "旧设备纪念品",
                    "amount_cents": 4500,
                    "category": "shopping",
                }
            )
            db.execute(
                "UPDATE plans SET itinerary = ? WHERE version_id = ?",
                (json.dumps(itin_v4, ensure_ascii=False), v4),
            )
            db.execute(
                "INSERT INTO exchange_outbound_operations("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, raw_command_json, expected_revision_id, "
                "source_revision_id, session_id, branch_id, entity_id, "
                "origin_dataset_id, origin_source_device_id, origin_operation_id, "
                "delivery_state, created_at, updated_at"
                ") VALUES (?, 'desktop-device-1', 'op-legacy-unmapped', 'expense.patch', ?, "
                "'cafebabe', '{}', '{\"patch\":{\"amount_cents\":4800}}', ?, ?, ?, ?, "
                "'legacy-ghost-exp', NULL, NULL, NULL, 'unsent', '2026-12-01T00:01:00+00:00', "
                "'2026-12-01T00:01:00+00:00')",
                (dataset_id, CANONICAL_PROFILE, v4, v4, travel_id, main_branch),
            )
            db.commit()
    finally:
        srv1.stop()

    # Restart and verify all 3 non-deliverable classifications remain exact!
    srv2 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info2 = srv2.start()
    try:
        st_s, status = _control_call(state_dir, "GET", "/control/status")
        assert st_s == 200
        assert status["outbound_corrections_summary"]["unknown_origin"] == 2
        st_ob, ob_resp = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob == 200
        ob = ob_resp["outbound_corrections"]
        assert ob["summary"]["deliverable"] == 0
        assert ob["summary"]["undeliverable_revoked"] == 1
        assert ob["summary"]["undeliverable_ungranted"] == 1
        assert ob["summary"]["unknown_origin"] == 2
        assert ob["summary"]["total"] == 4

        by_entity = {
            (i["operation_id"] if i["operation_id"].startswith("op-legacy") else i["entity_id"]): i
            for i in ob["items"]
        }
        assert by_entity["iso-exp-a"]["classification"] == "undeliverable_revoked"
        assert by_entity["iso-exp-a"]["queued_timing"] == "before_revoke"
        assert by_entity["iso-exp-d"]["classification"] == "undeliverable_ungranted"
        assert by_entity["iso-exp-d"]["reason"] == "device_rebound"
        assert by_entity["op-legacy-partial"]["classification"] == "unknown_origin"
        assert by_entity["op-legacy-partial"]["reason"] == "origin_unverifiable"
        assert by_entity["op-legacy-unmapped"]["classification"] == "unknown_origin"
        assert by_entity["op-legacy-unmapped"]["reason"] == "device_mapping_unknown"

        # Active Device D (now on fork_branch) cannot pull ANY of these 4 records!
        st_pd, pull_d = pinned_https_request(
            info2["lan_host"],
            info2["lan_port"],
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=info2["cert_sha256"],
            body={},
            headers=hdr_d,
        )
        assert st_pd == 200 and pull_d == {"ok": True, "items": []}
    finally:
        srv2.stop()


# ---------------------------------------------------------------------------
# Test 3: Legacy pre-upgrade revoked data (NO device_exchange_grant_history)
# ---------------------------------------------------------------------------


def test_legacy_pre_upgrade_revoked_data_preserves_unknown_origin_and_blocks_new_device(
    tmp_path: Path,
):
    """Upgrading a pre-history pairing DB with a previously revoked device keeps unknown-origin
    corrections intact and prevents any newly paired device from pulling or confirming them."""
    source_db = tmp_path / "legacy-source" / "travel.sqlite"
    source_db.parent.mkdir(mode=0o700)
    state_dir = tmp_path / "legacy-pairing"
    seed = _create_normal_app_db(source_db)
    travel_id = seed["travel_id"]
    branch_id = seed["branch_id"]
    enabled = enable_source_sync(source_db)
    dataset_id = str(enabled["dataset_id"])

    # 1. Simulate a pre-upgrade pairing + expense create + desktop edit + revoke, then strip
    #    device_exchange_grant_history so pairing.sqlite matches the exact pre-upgrade schema!
    srv_old = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    info_old = srv_old.start()
    try:
        host, port, pin = info_old["lan_host"], info_old["lan_port"], info_old["cert_sha256"]
        dev_old = _pair_device(
            state_dir,
            host=host,
            port=port,
            pin=pin,
            device_id="legacy-revoked-dev",
            device_name="旧版已撤权手机",
        )
        hdr_old = {
            "Authorization": f"Bearer {dev_old['token']}",
            "X-Device-Id": dev_old["device_id"],
        }
        assert (
            _bind_device(
                state_dir,
                device_id="legacy-revoked-dev",
                dataset_id=dataset_id,
                source_device_id="biz-legacy-revoked",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )
        st_c, res_c = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="biz-legacy-revoked",
                operation_id="op-legacy-rev-create",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-legacy-rev",
                expected_revision_id=seed["head_revision_id"],
                amount_cents=1723,
                title="旧版已撤权消费",
            ),
            headers=hdr_old,
        )
        assert st_c == 200
        v_created = res_c["receipt"]["result_revision_id"]
        _desktop_put_expense(
            source_db,
            version_id=v_created,
            expense_id="exp-legacy-rev",
            title="旧版已撤权消费",
            amount="21.50",
            notes="手机离线记账",
        )
        assert (
            _control_call(
                state_dir,
                "POST",
                "/control/devices/revoke",
                {"device_id": "legacy-revoked-dev"},
            )[0]
            == 200
        )
    finally:
        srv_old.stop()

    # Drop device_exchange_grant_history to reproduce exact pre-upgrade revoked DB state.
    with closing(sqlite3.connect(state_dir / "pairing.sqlite")) as pdb:
        pdb.execute("DROP TABLE IF EXISTS device_exchange_grant_history")
        pdb.commit()

    with closing(sqlite3.connect(source_db)) as db:
        db.row_factory = sqlite3.Row
        ob_row = db.execute(
            "SELECT * FROM exchange_outbound_operations WHERE entity_id = 'exp-legacy-rev'"
        ).fetchone()
        assert ob_row is not None
        legacy_op = dict(ob_row)

    # 2. Boot upgraded server on the legacy pre-upgrade pairing DB.
    srv_up = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=source_db,
        allow_source_sync=True,
    )
    info_up = srv_up.start()
    try:
        host2, port2, pin2 = info_up["lan_host"], info_up["lan_port"], info_up["cert_sha256"]

        # Unmapped legacy correction is preserved and honestly classified as unknown_origin.
        st_ob, ob_resp = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob == 200
        ob = ob_resp["outbound_corrections"]
        assert ob["summary"]["unknown_origin"] == 1
        assert ob["summary"]["deliverable"] == 0
        assert ob["items"][0]["operation_id"] == legacy_op["operation_id"]
        assert ob["items"][0]["classification"] == "unknown_origin"
        assert ob["items"][0]["reason"] == "device_mapping_unknown"
        assert ob["items"][0]["deliverable"] is False

        # Pair a brand-new device after upgrade:
        dev_new = _pair_device(
            state_dir,
            host=host2,
            port=port2,
            pin=pin2,
            device_id="post-upgrade-new-dev",
            device_name="升级后新手机",
        )
        hdr_new = {
            "Authorization": f"Bearer {dev_new['token']}",
            "X-Device-Id": dev_new["device_id"],
        }

        # (a) Attempting to bind the new device to biz-legacy-revoked MUST be rejected (409)!
        st_hijack, res_hijack = _bind_device(
            state_dir,
            device_id="post-upgrade-new-dev",
            dataset_id=dataset_id,
            source_device_id="biz-legacy-revoked",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        assert st_hijack == 409 and res_hijack == {
            "ok": False,
            "error": "source_device_already_bound",
        }

        # (b) Bind new device with its own business source ID: it CANNOT pull OR confirm!
        assert (
            _bind_device(
                state_dir,
                device_id="post-upgrade-new-dev",
                dataset_id=dataset_id,
                source_device_id="biz-post-upgrade-new",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )
        st_pull, res_pull = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_new,
        )
        assert st_pull == 200 and res_pull == {"ok": True, "items": []}

        forged_confirm = _confirm_payload(
            legacy_op,
            mobile_rev="m-forged-1",
            travel_id=travel_id,
            branch_id=branch_id,
        )
        st_conf, res_conf = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin2,
            body=forged_confirm,
            headers=hdr_new,
        )
        assert st_conf == 403 and res_conf["confirmed"] is False

        # (c) Legacy revoked device itself still gets 403 device_revoked on pull and confirm.
        st_old_p, res_old_p = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_old,
        )
        assert st_old_p == 403 and res_old_p["error"] == "device_revoked"
        st_old_c, res_old_c = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin2,
            body=forged_confirm,
            headers=hdr_old,
        )
        assert st_old_c == 403 and res_old_c["error"] == "device_revoked"

        # (d) Record stays preserved in SQLite as unsent + unknown_origin; ledger & receipt intact!
        ledger = _read_ledger_and_receipts(source_db, branch_id)
        assert ledger["expenses"]["exp-legacy-rev"] == 2150
        assert len(ledger["receipts"]) == 1
        assert ledger["outbound"][0]["delivery_state"] == "unsent"
        st_ob2, ob_resp2 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob2 == 200
        assert ob_resp2["outbound_corrections"]["summary"]["unknown_origin"] == 1
        assert ob_resp2["outbound_corrections"]["summary"]["deliverable"] == 0
    finally:
        srv_up.stop()


# ---------------------------------------------------------------------------
# Test 4: Deliverable status strictly matches actual `can_write` permission
# ---------------------------------------------------------------------------


def test_deliverable_status_matches_actual_can_write_permission(tmp_path: Path):
    """When an active grant has can_write=False, pull/confirm return 403 and status is NOT
    deliverable; re-enabling can_write restores both deliverable status and pull/confirm."""
    trip_work = tmp_path / "perm-trip"
    state_dir = tmp_path / "perm-pairing"
    ctx = _init_handoff_trip(trip_work)
    trip_db = Path(ctx["database"])
    dataset_id, travel_id, branch_id = (
        str(ctx["dataset_id"]),
        str(ctx["travel_id"]),
        str(ctx["branch_id"]),
    )

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]
        dev = _pair_device(
            state_dir,
            host=host,
            port=port,
            pin=pin,
            device_id="perm-dev-1",
            device_name="权限校验手机",
        )
        hdr = {"Authorization": f"Bearer {dev['token']}", "X-Device-Id": dev["device_id"]}

        assert (
            _bind_device(
                state_dir,
                device_id="perm-dev-1",
                dataset_id=dataset_id,
                source_device_id="perm-biz-1",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )
        st_c, res_c = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="perm-biz-1",
                operation_id="op-perm-create",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-perm-1",
                expected_revision_id=ctx["current_revision_id"],
                amount_cents=1500,
                title="门票",
            ),
            headers=hdr,
        )
        assert st_c == 200
        v1 = res_c["receipt"]["result_revision_id"]
        _desktop_put_expense(
            trip_db,
            version_id=v1,
            expense_id="exp-perm-1",
            title="门票",
            amount="19.50",
            notes="手机离线记账",
        )

        # With can_write=True: deliverable == 1.
        st_ob1, ob1 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob1 == 200
        assert ob1["outbound_corrections"]["summary"]["deliverable"] == 1
        assert ob1["outbound_corrections"]["items"][0]["deliverable"] is True

        # Switch same active device grant to read-only (can_write=False)!
        st_ro, _ = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "perm-dev-1",
                "dataset_id": dataset_id,
                "source_device_id": "perm-biz-1",
                "travel_id": travel_id,
                "branch_id": branch_id,
                "can_write": False,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
            },
        )
        assert st_ro == 200

        # Actual pull & confirm return 403 unauthorized, AND status reports NOT deliverable!
        st_p_ro, res_p_ro = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            body={},
            headers=hdr,
        )
        assert st_p_ro == 403 and res_p_ro == {"ok": False, "error": "unauthorized"}

        st_stat, stat = _control_call(state_dir, "GET", "/control/status")
        assert st_stat == 200
        assert stat["outbound_corrections_summary"]["deliverable"] == 0
        assert stat["outbound_corrections_summary"]["undeliverable_ungranted"] == 1
        st_ob2, ob2 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob2 == 200
        item_ro = ob2["outbound_corrections"]["items"][0]
        assert item_ro["classification"] == "undeliverable_ungranted"
        assert item_ro["deliverable"] is False
        assert item_ro["reason"] == "write_permission_disabled"

        # Re-enable can_write=True -> deliverable again AND pull/confirm succeed!
        assert (
            _bind_device(
                state_dir,
                device_id="perm-dev-1",
                dataset_id=dataset_id,
                source_device_id="perm-biz-1",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )
        st_ob3, ob3 = _control_call(state_dir, "GET", "/control/outbound-corrections")
        assert st_ob3 == 200
        assert ob3["outbound_corrections"]["summary"]["deliverable"] == 1
        assert ob3["outbound_corrections"]["items"][0]["deliverable"] is True

        st_p_ok, pull_ok = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            body={},
            headers=hdr,
        )
        assert st_p_ok == 200 and len(pull_ok["items"]) == 1
        st_cf_ok, cf_ok = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin,
            body=_confirm_payload(
                pull_ok["items"][0],
                mobile_rev="m-perm-1",
                travel_id=travel_id,
                branch_id=branch_id,
            ),
            headers=hdr,
        )
        assert st_cf_ok == 200 and cf_ok["confirmed"] is True
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# Test 5: Liveness & /control/status decoupled from huge history detail size
# ---------------------------------------------------------------------------


def test_liveness_decoupled_from_large_history_payload(tmp_path: Path):
    """Even with >1.5 MB of historical outbound rows and grant history, /control/health and
    /control/status stay tiny and fast while /control/outbound-corrections supports pagination."""
    trip_work = tmp_path / "huge-trip"
    state_dir = tmp_path / "huge-pairing"
    ctx = _init_handoff_trip(trip_work)
    trip_db = Path(ctx["database"])
    dataset_id, travel_id, branch_id = (
        str(ctx["dataset_id"]),
        str(ctx["travel_id"]),
        str(ctx["branch_id"]),
    )

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]
        dev_a = _pair_device(
            state_dir, host=host, port=port, pin=pin, device_id="huge-dev-a", device_name="旧机 A"
        )
        dev_b = _pair_device(
            state_dir, host=host, port=port, pin=pin, device_id="huge-dev-b", device_name="离线机 B"
        )
        hdr_a = {"Authorization": f"Bearer {dev_a['token']}", "X-Device-Id": dev_a["device_id"]}
        hdr_b = {"Authorization": f"Bearer {dev_b['token']}", "X-Device-Id": dev_b["device_id"]}
        assert (
            _bind_device(
                state_dir,
                device_id="huge-dev-a",
                dataset_id=dataset_id,
                source_device_id="huge-biz-a",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )
        assert (
            _bind_device(
                state_dir,
                device_id="huge-dev-b",
                dataset_id=dataset_id,
                source_device_id="huge-biz-b",
                travel_id=travel_id,
                branch_id=branch_id,
            )[0]
            == 200
        )

        # Create one expense per device, edit both, then revoke dev_a.
        st_ca, res_ca = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="huge-biz-a",
                operation_id="op-huge-ca",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-huge-a",
                expected_revision_id=ctx["current_revision_id"],
                amount_cents=1000,
                title="饮品 A",
            ),
            headers=hdr_a,
        )
        assert st_ca == 200
        v1 = res_ca["receipt"]["result_revision_id"]
        st_cb, res_cb = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=dataset_id,
                source_device_id="huge-biz-b",
                operation_id="op-huge-cb",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-huge-b",
                expected_revision_id=v1,
                amount_cents=2000,
                title="饮品 B",
            ),
            headers=hdr_b,
        )
        assert st_cb == 200
        v2 = res_cb["receipt"]["result_revision_id"]
        v3 = _desktop_put_expense(
            trip_db,
            version_id=v2,
            expense_id="exp-huge-a",
            title="饮品 A",
            amount="12.00",
            notes="手机离线记账",
        )
        _desktop_put_expense(
            trip_db,
            version_id=v3,
            expense_id="exp-huge-b",
            title="饮品 B",
            amount="22.00",
            notes="手机离线记账",
        )
        assert (
            _control_call(
                state_dir, "POST", "/control/devices/revoke", {"device_id": "huge-dev-a"}
            )[0]
            == 200
        )

        # Inject 1,200 confirmed outbound rows (>1.5 MB raw JSON) + 200 grant history rows.
        padding = "x" * 1200
        big_raw = json.dumps({"patch": {"amount_cents": 500}, "pad": padding})
        with closing(sqlite3.connect(trip_db)) as db:
            rows_to_insert = [
                (
                    dataset_id,
                    "desktop-device-1",
                    f"op-hist-confirmed-{i:04d}",
                    CANONICAL_PROFILE,
                    "deadbeef",
                    "{}",
                    big_raw,
                    v2,
                    v3,
                    travel_id,
                    branch_id,
                    "exp-huge-a",
                    dataset_id,
                    "huge-biz-a",
                    "op-huge-ca",
                    "confirmed",
                    f"m-hist-{i:04d}",
                    "2026-12-01T00:00:00+00:00",
                    "2026-12-01T00:00:00+00:00",
                    "2026-12-01T00:00:00+00:00",
                )
                for i in range(1200)
            ]
            db.executemany(
                "INSERT INTO exchange_outbound_operations("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, raw_command_json, expected_revision_id, "
                "source_revision_id, session_id, branch_id, entity_id, "
                "origin_dataset_id, origin_source_device_id, origin_operation_id, "
                "delivery_state, confirmed_mobile_revision_id, confirmed_at, created_at, "
                "updated_at) VALUES (?, ?, ?, 'expense.patch', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?)",
                rows_to_insert,
            )
            db.commit()

        with closing(sqlite3.connect(state_dir / "pairing.sqlite")) as pdb:
            pdb.executemany(
                "INSERT INTO device_exchange_grant_history("
                "paired_device_id, device_name, dataset_id, source_device_id, "
                "travel_id, branch_id, grant_version, granted_at, ended_at, end_reason"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'rebound')",
                [
                    (
                        f"hist-dev-{i}",
                        f"历史设备 {i} " + ("z" * 400),
                        dataset_id,
                        f"hist-biz-{i}",
                        travel_id,
                        branch_id,
                        f"gv-000000000000-{i + 1}",
                        "2026-12-01T00:00:00+00:00",
                        "2026-12-01T00:01:00+00:00",
                    )
                    for i in range(200)
                ],
            )
            pdb.commit()

        # 1. /control/health is tiny (< 1 KB) and O(1).
        st_h, health = _control_call(state_dir, "GET", "/control/health")
        assert st_h == 200 and health["ok"] is True and health["status"] == "ok"
        assert len(json.dumps(health).encode("utf-8")) < 1024

        # 2. /control/status stays small (< 32 KB) with O(1) summary and NO unbounded detail lists!
        st_s, status = _control_call(state_dir, "GET", "/control/status")
        assert st_s == 200 and status["ok"] is True
        assert "outbound_corrections" not in status
        assert "exchange_grant_history" not in status
        assert len(json.dumps(status).encode("utf-8")) < 32 * 1024
        assert status["outbound_corrections_summary"]["total"] == 1202
        assert status["outbound_corrections_summary"]["confirmed"] == 1200
        assert status["outbound_corrections_summary"]["deliverable"] == 1
        assert status["outbound_corrections_summary"]["undeliverable_revoked"] == 1

        # 3. /control/outbound-corrections?limit=10 prioritizes pending/revoked items!
        st_ob, ob_page = _control_call(
            state_dir, "GET", "/control/outbound-corrections?limit=10&offset=0"
        )
        assert st_ob == 200
        ob = ob_page["outbound_corrections"]
        assert ob["summary"]["total"] == 1202
        assert ob["items_total"] == 1202
        assert ob["items_truncated"] is True
        assert len(ob["items"]) == 10
        top_classes = [it["classification"] for it in ob["items"][:2]]
        assert set(top_classes) == {"deliverable", "undeliverable_revoked"}
        all_ids = []
        for offset in range(0, ob["items_total"], 100):
            code, page = _control_call(
                state_dir, "GET", f"/control/outbound-corrections?limit=100&offset={offset}"
            )
            assert code == 200
            assert "exchange_grant_history" not in page
            all_ids.extend(row["operation_id"] for row in page["outbound_corrections"]["items"])
        assert len(set(all_ids)) == len(all_ids) == ob["items_total"]
        assert all_ids[:10] == [row["operation_id"] for row in ob["items"]]

    finally:
        srv.stop()


def test_pairing_only_server_requires_trip_before_grant(tmp_path: Path):
    srv = ForegroundPairingServer(tmp_path, bind_host="127.0.0.1", port=0)
    srv.start()
    try:
        code, result = _bind_device(
            tmp_path,
            device_id="test-phone",
            dataset_id="sample",
            source_device_id="sample-phone",
            travel_id="sample-trip",
            branch_id="sample-branch",
        )
        assert code == 409 and result["error"] == "exchange_not_enabled"
        assert srv.store.list_exchange_grants() == []
    finally:
        srv.stop()
