"""Real normal-app source DB & pinned HTTPS integration tests for expense-create 0.2.0-candidate.2.

Covers Roadmap Item 16:
- I01: Opt-in capability advertisement in GET /exchange/scope (0.1.0-candidate.2) without
       changing scope_sha256; disabled server rejects 0.2.0-candidate.2; legacy 0.1.0 default.
- I02: Pre-upgrade legacy source DB upgrade (NULL parent_version_id), desktop itinerary edit,
       ancestor_append with snapshot permissions OFF, and legacy 0.1.0 baseline_conflict parity.
- I03: Desktop adding another expense, dropped HTTPS reply after commit, server reopen,
       further desktop advance, pinned 0.2.0-candidate.2 lookup & exact original bytes retry.
- I04: Historical 0.1.0 receipts returned as receipt_format="legacy_0.1.0" with explicit null
       merge_mode/base/applied_onto (ZERO fabrication), plus capability-disabled fallback lookup.
- I05: Forked branch fork_version_id, seq gap, duplicate seq, missing plans row, broken parent,
       and cyclic parent_version_id (including baseline inside cycle) -> 409 unprovable_ancestor.
- I06: Entity collision (entity_exists) & intervening create+delete (entity_history_conflict).
- I07: HTTPS 128 KiB raw body vs 64 KiB canonical byte boundaries & 129-char revision ID parity.
- I08: Desktop corrects old mobile expense FIRST (R0->R1, unconfirmed P1), THEN mobile submits
       offline new expense E2(R0) -> commits R1->R2 keeping P1 deliverable; mobile confirms E2
       without jumping synced_desktop_revision_id past R0, pulls/applies/confirms P1(R0->R1) via
       expense-patch-candidate.2, bridges R1->R2, and confirms a follow-up patch P2(R2->R3).
- I09: Unorderable unconfirmed outbound patch (itinerary edit before or after patch) -> 409
       outbound_patch_order_conflict with zero writes, preserving both desktop & mobile pending.
- I10: In-flight write lock -> 200 unknown/storage_busy for both 0.1.0 & 0.2.0-candidate.2,
       followed by settled committed (after commit) and not_found_at_settled_read (after rollback).
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import secrets
import shutil
import socket
import sqlite3
import ssl
import sys
import threading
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
from app.services.exchange_receive import (
    CONTRACT_CANDIDATE_ID,
    CONTRACT_VERSION_V020_CANDIDATE,
    EXPENSE_CREATE_VERSION_HEADER,
    MAX_CANONICAL_BYTES,
    MAX_RAW_BODY_BYTES,
    canonicalize_exchange_intent,
)
from app.services.exchange_scope import compute_scope_sha256
from app.storage.database import create_connection
from app.storage.session_store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop.expense_executor import canonicalize_intent as formal_v010_canonicalize  # noqa: E402
from desktop.expense_patch_candidate import (  # noqa: E402
    PatchScope,
    apply_desktop_patch,
    init_mobile_replica,
)
from desktop.lan_pairing import (  # noqa: E402
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)
from desktop.sync_database import enable_source_sync  # noqa: E402

BUNDLE_C2_DIR = REPO_ROOT / "contracts" / "expense-create-v0.2.0-candidate.2"
V020_C2 = CONTRACT_VERSION_V020_CANDIDATE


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


def _seed_normal_app_source_db(db_path: Path) -> dict[str, Any]:
    """Create a real fictional normal-app DB with main + forked branch, then enable source sync."""

    async def _seed() -> dict[str, Any]:
        async with _open_normal_app_client(db_path) as client:
            s1 = (await client.post("/api/sessions", json={"title": "虚构杭州三日游"})).json()
            t1_id = s1["session"]["id"]
            t1_main = s1["branches"][0]["id"]
            t1_v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "虚构杭州三日游", "session_id": t1_id, "branch_id": t1_main},
                )
            ).json()["version_id"]
            base_exp = await client.post(
                f"/api/versions/{t1_v1}/expenses",
                json={
                    "title": "初始高铁票",
                    "amount": "150.00",
                    "category": "transport",
                    "request_id": "seed-init-exp",
                },
            )
            assert base_exp.status_code == 200, base_exp.text
            t1_v2 = base_exp.json()["version"]["id"]
            init_exp_id = base_exp.json()["itinerary"]["expenses"][0]["id"]

            fork_resp = await client.post(
                f"/api/sessions/{t1_id}/branches",
                json={
                    "title": "西溪备选",
                    "parent_branch_id": t1_main,
                    "fork_version_id": t1_v2,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            t1_fork = next(b["id"] for b in fork_resp.json()["items"] if b["id"] != t1_main)
            fork_vers = (await client.get(f"/api/branches/{t1_fork}/versions")).json()["items"]
            fork_head = fork_vers[-1]["id"]
            detail = (await client.get(f"/api/versions/{t1_v2}")).json()
            day1_act = detail["itinerary"]["days"][0]["activities"][0]
            return {
                "travel_id": t1_id,
                "main_branch_id": t1_main,
                "main_v1": t1_v1,
                "main_head": t1_v2,
                "fork_branch_id": t1_fork,
                "fork_head": fork_head,
                "init_expense_id": init_exp_id,
                "day1_activity_id": day1_act["id"],
            }

    seeded = asyncio.run(_seed())
    identity = enable_source_sync(db_path)
    seeded["dataset_id"] = str(identity["dataset_id"])
    return seeded


def _desktop_edit_itinerary(
    db_path: Path, *, version_id: str, activity_id: str, new_title: str
) -> str:
    async def _run() -> str:
        async with _open_normal_app_client(db_path) as client:
            detail = (await client.get(f"/api/versions/{version_id}")).json()
            days = detail["itinerary"]["days"]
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
                        "notes": act.get("notes") or "",
                    }
                },
            )
            assert resp.status_code == 200, resp.text
            return str(resp.json()["version"]["id"])

    return asyncio.run(_run())


def _desktop_add_expense(
    db_path: Path, *, version_id: str, title: str, amount: str, request_id: str
) -> tuple[str, str]:
    async def _run() -> tuple[str, str]:
        async with _open_normal_app_client(db_path) as client:
            resp = await client.post(
                f"/api/versions/{version_id}/expenses",
                json={
                    "title": title,
                    "amount": amount,
                    "category": "meal",
                    "request_id": request_id,
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            exps = body["itinerary"]["expenses"]
            added = next(e for e in exps if e["title"] == title)
            return str(body["version"]["id"]), str(added["id"])

    return asyncio.run(_run())


def _desktop_edit_expense_amount(
    db_path: Path, *, version_id: str, expense_id: str, new_amount: str
) -> str:
    async def _run() -> str:
        async with _open_normal_app_client(db_path) as client:
            detail = (await client.get(f"/api/versions/{version_id}")).json()
            exp = next(e for e in detail["itinerary"]["expenses"] if e["id"] == expense_id)
            resp = await client.put(
                f"/api/versions/{version_id}/expenses/{expense_id}",
                json={
                    "title": exp["title"],
                    "amount": new_amount,
                    "category": exp["category"],
                    "notes": exp.get("notes") or "",
                },
            )
            assert resp.status_code == 200, resp.text
            return str(resp.json()["version"]["id"])

    return asyncio.run(_run())


def _desktop_delete_expense(db_path: Path, *, version_id: str, expense_id: str) -> str:
    async def _run() -> str:
        async with _open_normal_app_client(db_path) as client:
            resp = await client.delete(f"/api/versions/{version_id}/expenses/{expense_id}")
            assert resp.status_code == 200, resp.text
            return str(resp.json()["version"]["id"])

    return asyncio.run(_run())


def _read_branch_head_state(db_path: Path, branch_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        ver = conn.execute(
            "SELECT id, seq, parent_version_id FROM versions WHERE branch_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
        assert ver is not None
        plan = conn.execute(
            "SELECT itinerary FROM plans WHERE version_id = ?", (ver["id"],)
        ).fetchone()
        itin = json.loads(plan["itinerary"])
        rev_cnt = conn.execute(
            "SELECT COUNT(*) FROM versions WHERE branch_id = ?", (branch_id,)
        ).fetchone()[0]
        rcpt_cnt = conn.execute(
            "SELECT COUNT(*) FROM exchange_operation_receipts WHERE branch_id = ?",
            (branch_id,),
        ).fetchone()[0]
        outbound = [
            dict(r)
            for r in conn.execute(
                "SELECT operation_id, expected_revision_id, source_revision_id, entity_id, "
                "delivery_state FROM exchange_outbound_operations WHERE branch_id = ? "
                "ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
    return {
        "head_id": str(ver["id"]),
        "head_seq": int(ver["seq"]),
        "parent_version_id": ver["parent_version_id"],
        "revision_count": int(rev_cnt),
        "receipt_count": int(rcpt_cnt),
        "expenses": itin.get("expenses") or [],
        "day1_title": itin["days"][0]["activities"][0]["title"],
        "outbound": outbound,
    }


def _pair_and_bind(
    srv: ForegroundPairingServer,
    info: dict[str, Any],
    *,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
    paired_device_id: str = "paired-phone-1",
    source_device_id: str = "mobile-dev-1",
    can_read_expense_snapshot: bool = False,
    can_read_itinerary_snapshot: bool = False,
) -> tuple[dict[str, str], str]:
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])
    sess = srv.coordinator.open_pairing_session(ttl_seconds=120)
    nonce = secrets.token_hex(12)
    st_req, req = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/request",
        expected_cert_sha256=pin,
        body={
            "pairing_session_id": sess["pairing_session_id"],
            "pairing_code": sess["pairing_code"],
            "device_id": paired_device_id,
            "device_name": "Test Android",
            "client_nonce": nonce,
        },
    )
    assert st_req == 200
    sas = compute_sas_code(
        pairing_code=sess["pairing_code"],
        cert_sha256=pin,
        pairing_session_id=sess["pairing_session_id"],
        device_id=paired_device_id,
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    assert srv.coordinator.approve_request(req["request_id"], sas)[0] == 200
    st_done, done = pinned_https_request(
        host,
        port,
        "POST",
        "/pair/complete",
        expected_cert_sha256=pin,
        body={
            "request_id": req["request_id"],
            "device_id": paired_device_id,
            "client_nonce": nonce,
            "sas_code": sas,
        },
    )
    assert st_done == 200
    grant = srv.coordinator.bind_exchange_grant(
        paired_device_id=paired_device_id,
        dataset_id=dataset_id,
        source_device_id=source_device_id,
        travel_id=travel_id,
        branch_id=branch_id,
        can_write=True,
        can_lookup_receipt=True,
        can_read_expense_snapshot=can_read_expense_snapshot,
        can_read_itinerary_snapshot=can_read_itinerary_snapshot,
        trip_db=srv.exchange_bridge.trip_db if srv.exchange_bridge else None,
    )
    assert grant is not None
    headers = {
        "Authorization": f"Bearer {done['device_token']}",
        "X-Device-Id": paired_device_id,
    }
    return headers, str(grant["grant_version"])


def _build_create_cmd(
    *,
    dataset_id: str,
    source_device_id: str,
    operation_id: str,
    travel_id: str,
    branch_id: str,
    entity_id: str,
    expected_revision_id: str,
    title: str = "手机离线消费",
    amount_cents: int = 3500,
    notes: str = "",
) -> bytes:
    doc = {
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
            "notes": notes,
            "receipt_ids": [],
            "allow_shared_receipts": False,
            "budget_item_id": None,
            "settles_budget": False,
        },
    }
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _build_lookup_query(*, dataset_id: str, source_device_id: str, operation_id: str) -> bytes:
    doc = {
        "profile": "p1-host-query-1",
        "kind": "receipt.lookup",
        "operation": {
            "dataset_id": dataset_id,
            "source_device_id": source_device_id,
            "operation_id": operation_id,
        },
    }
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _raw_tls_post_duplicate_header(
    host: str,
    port: int,
    path: str,
    *,
    auth_headers: dict[str, str],
    header_pairs: list[tuple[str, str]],
    body: bytes,
) -> tuple[int, dict[str, Any]]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw_sock = socket.create_connection((host, port), timeout=5.0)
    tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
    try:
        conn = http.client.HTTPSConnection(host, port, timeout=5.0, context=ctx)
        conn.sock = tls_sock
        conn.putrequest("POST", path)
        conn.putheader("Host", f"{host}:{port}")
        conn.putheader("Content-Type", "application/json; charset=utf-8")
        conn.putheader("Content-Length", str(len(body)))
        for k, v in auth_headers.items():
            conn.putheader(k, v)
        for k, v in header_pairs:
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        tls_sock.close()


def test_contract_bundle_v020_c2_digests_and_formal_v010_parity() -> None:
    """Verify 0.2.0-candidate.2 manifest, digests against both formal 0.1.0 parsers, and mapping."""
    manifest = json.loads((BUNDLE_C2_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["contract_id"] == CONTRACT_CANDIDATE_ID
    assert manifest["contract_version"] == V020_C2
    assert manifest["status"] == "candidate"
    assert manifest["shared_contract_version"] is None
    for name, expected_sha in manifest["files"].items():
        actual_sha = hashlib.sha256((BUNDLE_C2_DIR / name).read_bytes()).hexdigest()
        assert actual_sha == expected_sha, name

    digests = json.loads((BUNDLE_C2_DIR / "canonical-digests.json").read_text(encoding="utf-8"))
    computed: dict[str, str] = {}
    for case in digests["cases"]:
        raw = case["raw_json"].encode("utf-8")
        _, b_formal, s_formal = formal_v010_canonicalize(raw, case["channel"])
        _, b_backend, s_backend = canonicalize_exchange_intent(raw, case["channel"])
        assert b_formal == b_backend and s_formal == s_backend, case["id"]
        assert b_backend.decode("utf-8") == case["canonical_json"]
        assert b_backend.hex() == case["canonical_utf8_hex"]
        assert s_backend == case["sha256"]
        computed[case["id"]] = s_backend
    for rel in digests["relations"]:
        vals = {computed[cid] for cid in rel["ids"]}
        if rel["relation"] == "same":
            assert len(vals) == 1
        else:
            assert len(vals) == len(rel["ids"])


def test_i01_scope_capabilities_opt_in_and_legacy_default(tmp_path: Path) -> None:
    """I01: Opt-in flag controls scope capabilities and 0.2.0-candidate.2 acceptance."""
    db_path = tmp_path / "source.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    # 1. Default (opt-in OFF): no capabilities in scope, 0.2.0-candidate.2 rejected, 0.1.0 works.
    srv_off = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=False
    )
    info = srv_off.start()
    try:
        auth, gv = _pair_and_bind(
            srv_off,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        st_sc2, body_sc2 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**auth, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        assert st_sc2 == 200
        assert "capabilities" not in body_sc2
        scope_sha_before = body_sc2["scope"]["scope_sha256"]

        cmd = _build_create_cmd(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i01-v2",
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            entity_id="exp-i01-v2",
            expected_revision_id=seeded["main_head"],
        )
        st_rej, body_rej = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_rej == 400 and body_rej == {"ok": False, "error": "unsupported_contract_version"}
    finally:
        srv_off.stop()

    # 2. Reopen with opt-in ON: scope 0.1.0-candidate.2 advertises capabilities cleanly.
    srv_on = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info2 = srv_on.start()
    try:
        host, port, pin = str(info2["lan_host"]), int(info2["lan_port"]), str(info2["cert_sha256"])
        st_sc1, body_sc1 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=auth,
        )
        assert st_sc1 == 200 and "capabilities" not in body_sc1

        st_sc2, body_sc2 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**auth, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        assert st_sc2 == 200
        assert body_sc2["scope"]["scope_sha256"] == scope_sha_before
        scope_copy = dict(body_sc2["scope"])
        sha_actual = scope_copy.pop("scope_sha256")
        assert compute_scope_sha256(scope_copy) == sha_actual
        assert body_sc2["capabilities"] == {
            "expense_create_versions": ["0.1.0", V020_C2],
            "expense_create_version_header": EXPENSE_CREATE_VERSION_HEADER,
            "max_raw_body_bytes": MAX_RAW_BODY_BYTES,
            "max_canonical_bytes": MAX_CANONICAL_BYTES,
        }

        # Unknown / old-candidate / duplicate header all fail closed with 400.
        for bad_ver in ("9.9.9", "0.2.0-candidate.1", ""):
            st_b, b_b = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: bad_ver,
                },
            )
            assert st_b == 400 and b_b["error"] == "unsupported_contract_version"

        st_dup, b_dup = _raw_tls_post_duplicate_header(
            host,
            port,
            "/exchange/expense-create",
            auth_headers={**auth, "X-Exchange-Grant-Version": gv},
            header_pairs=[
                (EXPENSE_CREATE_VERSION_HEADER, "0.1.0"),
                (EXPENSE_CREATE_VERSION_HEADER, V020_C2),
            ],
            body=cmd,
        )
        assert st_dup == 400 and b_dup["error"] == "unsupported_contract_version"
    finally:
        srv_on.stop()


def test_i02_legacy_source_db_upgrade_and_ancestor_append(tmp_path: Path) -> None:
    """I02: Pre-upgrade NULL parent_version_id DB proves lineage, snapshot perms stay OFF."""
    db_path = tmp_path / "legacy_source.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    # Simulate pre-upgrade legacy DB where historical versions had NULL parent_version_id.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE versions SET parent_version_id = NULL")
        conn.commit()

    r0 = seeded["main_head"]
    r1 = _desktop_edit_itinerary(
        db_path, version_id=r0, activity_id=seeded["day1_activity_id"], new_title="西湖灵隐新行程"
    )
    # Post-upgrade write records explicit parent_version_id = r0 on top of legacy NULL prefix.
    st_r1 = _read_branch_head_state(db_path, seeded["main_branch_id"])
    assert st_r1["head_id"] == r1 and st_r1["parent_version_id"] == r0

    srv = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info = srv.start()
    try:
        # Explicitly keep BOTH read-only snapshot permissions OFF.
        auth, gv = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            can_read_expense_snapshot=False,
            can_read_itinerary_snapshot=False,
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        # Confirm snapshot endpoints stay strictly 403 unauthorized.
        for snap_route in ("/exchange/expense-snapshot", "/exchange/itinerary-snapshot"):
            st_sn, _ = pinned_https_request(
                host,
                port,
                "GET",
                snap_route,
                expected_cert_sha256=pin,
                headers={**auth, "X-Exchange-Grant-Version": gv},
            )
            assert st_sn == 403

        cmd = _build_create_cmd(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i02-append",
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            entity_id="exp-i02-append",
            expected_revision_id=r0,
            title="西湖游船",
            amount_cents=6800,
        )
        # Legacy client (omitted & explicit 0.1.0) still gets frozen 409 baseline_conflict!
        for legacy_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: "0.1.0"}):
            st_leg, body_leg = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd,
                headers={**auth, "X-Exchange-Grant-Version": gv, **legacy_hdr},
            )
            assert st_leg == 409
            assert body_leg == {
                "ok": False,
                "error": "baseline_conflict",
                "current_revision_id": r1,
            }

        # New client (0.2.0-candidate.2) appends cleanly onto R1 -> R2!
        st_v2, body_v2 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_v2 == 200, body_v2
        assert body_v2["ok"] is True and body_v2["replayed"] is False
        assert body_v2["contract_version"] == V020_C2
        rcpt = body_v2["receipt"]
        assert rcpt["receipt_format"] == "v0.2.0"
        assert rcpt["merge_mode"] == "ancestor_append"
        assert rcpt["base_revision_id"] == r0
        assert rcpt["applied_onto_revision_id"] == r1
        r2 = rcpt["result_revision_id"]
        assert r2 != r1 and r2 != r0
    finally:
        srv.stop()

    after = _read_branch_head_state(db_path, seeded["main_branch_id"])
    assert after["head_id"] == r2
    assert after["parent_version_id"] == r1
    assert after["day1_title"] == "西湖灵隐新行程"
    assert len(after["expenses"]) == 2
    assert sum(int(e["amount_cents"]) for e in after["expenses"]) == 15000 + 6800
    assert after["receipt_count"] == 1


def test_i03_desktop_other_expense_dropped_reply_reopen_and_retry(tmp_path: Path) -> None:
    """I03: Desktop adds expense, mobile reply drops after commit, reopen + original retry."""
    db_path = tmp_path / "drop_retry.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    r0 = seeded["main_head"]
    r1, _ = _desktop_add_expense(
        db_path, version_id=r0, title="桌面新增茶歇", amount="28.00", request_id="desk-exp-i03"
    )
    cmd = _build_create_cmd(
        dataset_id=seeded["dataset_id"],
        source_device_id="mobile-dev-1",
        operation_id="op-i03-drop",
        travel_id=seeded["travel_id"],
        branch_id=seeded["main_branch_id"],
        entity_id="exp-i03-mob",
        expected_revision_id=r0,
        title="手机片儿川",
        amount_cents=2900,
    )
    _, _, expected_sha = canonicalize_exchange_intent(cmd, "control")

    srv1 = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info1 = srv1.start()
    try:
        auth, gv = _pair_and_bind(
            srv1,
            info1,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
        )
        assert srv1.exchange_bridge is not None
        srv1.exchange_bridge.arm_fault_once("after_commit_before_reply")
        dropped = False
        try:
            pinned_https_request(
                str(info1["lan_host"]),
                int(info1["lan_port"]),
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=str(info1["cert_sha256"]),
                raw_body=cmd,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
        except Exception:
            dropped = True
        assert dropped
    finally:
        srv1.stop()

    after_drop = _read_branch_head_state(db_path, seeded["main_branch_id"])
    r2 = after_drop["head_id"]
    assert r2 != r1 and len(after_drop["expenses"]) == 3

    # Desktop advances further (R2 -> R3) before mobile reconnects.
    r3, _ = _desktop_add_expense(
        db_path, version_id=r2, title="桌面后续打车", amount="19.00", request_id="desk-exp-i03-2"
    )

    # Full server restart / reopen; mobile uses pinned 0.2.0-candidate.2 lookup + original retry.
    srv2 = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info2 = srv2.start()
    try:
        host, port, pin = str(info2["lan_host"]), int(info2["lan_port"]), str(info2["cert_sha256"])
        q = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i03-drop",
        )
        st_lu, body_lu = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=q,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_lu == 200 and body_lu["state"] == "committed"
        lu_r = body_lu["receipt"]
        assert lu_r["intent_sha256"] == expected_sha
        assert lu_r["receipt_format"] == "v0.2.0"
        assert lu_r["merge_mode"] == "ancestor_append"
        assert lu_r["base_revision_id"] == r0
        assert lu_r["applied_onto_revision_id"] == r1
        assert lu_r["result_revision_id"] == r2

        # Replay exact original command bytes -> idempotent replay, zero duplicate ledger entry.
        st_rp, body_rp = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_rp == 200 and body_rp["replayed"] is True
        assert body_rp["receipt"] == lu_r
    finally:
        srv2.stop()

    final = _read_branch_head_state(db_path, seeded["main_branch_id"])
    assert final["head_id"] == r3
    assert len(final["expenses"]) == 4
    assert sum(int(e["amount_cents"]) for e in final["expenses"]) == 15000 + 2800 + 2900 + 1900
    assert final["receipt_count"] == 1


def test_i04_historical_v010_receipt_no_fabrication_and_downgrade_recovery(
    tmp_path: Path,
) -> None:
    """I04: Historical 0.1.0 receipt returns explicit null v0.2.0 fields; downgrade recovery."""
    db_path = tmp_path / "hist_v010.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    r0 = seeded["main_head"]
    cmd_v010 = _build_create_cmd(
        dataset_id=seeded["dataset_id"],
        source_device_id="mobile-dev-1",
        operation_id="op-i04-legacy",
        travel_id=seeded["travel_id"],
        branch_id=seeded["main_branch_id"],
        entity_id="exp-i04-legacy",
        expected_revision_id=r0,
        title="旧版010消费",
        amount_cents=1200,
    )
    _, _, sha_v010 = canonicalize_exchange_intent(cmd_v010, "control")

    srv = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info = srv.start()
    try:
        auth, gv = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        # Commit via frozen 0.1.0 (no version header).
        st_c1, body_c1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd_v010,
            headers={**auth, "X-Exchange-Grant-Version": gv},
        )
        assert st_c1 == 200 and body_c1["ok"] is True
        assert "merge_mode" not in body_c1["receipt"]
        r1 = body_c1["receipt"]["result_revision_id"]

        # Query & replay historical 0.1.0 receipt via 0.2.0-candidate.2 -> NO FABRICATION!
        q_leg = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i04-legacy",
        )
        st_q, body_q = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=q_leg,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_q == 200 and body_q["state"] == "committed"
        qr = body_q["receipt"]
        assert qr["intent_sha256"] == sha_v010
        assert qr["result_revision_id"] == r1
        assert qr["receipt_format"] == "legacy_0.1.0"
        assert qr["merge_mode"] is None
        assert qr["base_revision_id"] is None
        assert qr["applied_onto_revision_id"] is None

        st_rp, body_rp = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd_v010,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_rp == 200 and body_rp["replayed"] is True
        assert body_rp["receipt"] == qr

        # Now commit a 0.2.0-candidate.2 op and simulate server disabling v0.2.0 afterward.
        cmd_v2 = _build_create_cmd(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i04-v2",
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            entity_id="exp-i04-v2",
            expected_revision_id=r1,
            title="新版后降级恢复",
            amount_cents=2400,
        )
        _, _, sha_v2 = canonicalize_exchange_intent(cmd_v2, "control")
        st_c2, body_c2 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=cmd_v2,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_c2 == 200
        r2 = body_c2["receipt"]["result_revision_id"]
    finally:
        srv.stop()

    # Server restarts with capability disabled: 0.2.0 lookup -> 400; fallback 0.1.0 lookup recovers!
    srv_off = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=False
    )
    info_off = srv_off.start()
    try:
        host, port, pin = (
            str(info_off["lan_host"]),
            int(info_off["lan_port"]),
            str(info_off["cert_sha256"]),
        )
        q_v2 = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i04-v2",
        )
        st_dis, body_dis = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=q_v2,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_dis == 400 and body_dis["error"] == "unsupported_contract_version"

        st_fb, body_fb = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=q_v2,
            headers={**auth, "X-Exchange-Grant-Version": gv},
        )
        assert st_fb == 200 and body_fb["state"] == "committed"
        assert body_fb["receipt"]["intent_sha256"] == sha_v2
        assert body_fb["receipt"]["result_revision_id"] == r2
        assert "merge_mode" not in body_fb["receipt"]
    finally:
        srv_off.stop()


def test_i05_forked_branch_and_incomplete_history_zero_writes(tmp_path: Path) -> None:
    """I05: Fork parent rev, seq gap, dup seq, missing plan, and cycle -> 409 zero writes."""
    base_db = tmp_path / "base.sqlite"
    seeded = _seed_normal_app_source_db(base_db)
    # Advance main branch one more version so main has seq 1, 2, 3 (v1 -> v2 -> v3).
    v1 = seeded["main_v1"]
    v2 = seeded["main_head"]
    v3 = _desktop_edit_itinerary(
        base_db, version_id=v2, activity_id=seeded["day1_activity_id"], new_title="第三版行程"
    )
    fork_v2 = _desktop_edit_itinerary(
        base_db,
        version_id=seeded["fork_head"],
        activity_id=seeded["day1_activity_id"],
        new_title="备选第二版",
    )
    assert fork_v2 != seeded["fork_head"]

    def _run_unprovable_case(
        case_name: str,
        *,
        branch_id: str,
        expected_rev: str,
        mutate_sql: list[str] | None = None,
    ) -> None:
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        db_copy = case_dir / "source.sqlite"
        shutil.copy2(base_db, db_copy)
        case_ds = str(enable_source_sync(db_copy, allow_restored_copy=True)["dataset_id"])
        if mutate_sql:
            with closing(sqlite3.connect(db_copy)) as conn:
                conn.execute("PRAGMA foreign_keys=OFF")
                for stmt in mutate_sql:
                    conn.execute(stmt)
                conn.commit()
        before = _read_branch_head_state(db_copy, branch_id)
        srv = ForegroundPairingServer(
            case_dir / "state",
            trip_db=db_copy,
            allow_source_sync=True,
            enable_expense_create_v020=True,
        )
        info = srv.start()
        try:
            auth, gv = _pair_and_bind(
                srv,
                info,
                dataset_id=case_ds,
                travel_id=seeded["travel_id"],
                branch_id=branch_id,
            )
            cmd = _build_create_cmd(
                dataset_id=case_ds,
                source_device_id="mobile-dev-1",
                operation_id=f"op-{case_name}",
                travel_id=seeded["travel_id"],
                branch_id=branch_id,
                entity_id=f"exp-{case_name}",
                expected_revision_id=expected_rev,
            )
            st, body = pinned_https_request(
                str(info["lan_host"]),
                int(info["lan_port"]),
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=str(info["cert_sha256"]),
                raw_body=cmd,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st == 409, (case_name, st, body)
            assert body["error"] == "unprovable_ancestor", (case_name, body)
        finally:
            srv.stop()
        after = _read_branch_head_state(db_copy, branch_id)
        assert after == before, f"{case_name} mutated DB state!"

    # (a) Parent branch's fork_version_id submitted to forked child branch.
    _run_unprovable_case("fork_parent_rev", branch_id=seeded["fork_branch_id"], expected_rev=v2)
    # (b) Seq gap (middle version deleted).
    _run_unprovable_case(
        "seq_gap",
        branch_id=seeded["main_branch_id"],
        expected_rev=v1,
        mutate_sql=[f"DELETE FROM versions WHERE id = '{v2}'"],
    )
    # (c) Duplicate seq on same branch.
    _run_unprovable_case(
        "dup_seq",
        branch_id=seeded["main_branch_id"],
        expected_rev=v1,
        mutate_sql=[f"UPDATE versions SET seq = 1 WHERE id = '{v2}'"],
    )
    # (d) Missing plans row on intervening version v2.
    _run_unprovable_case(
        "missing_plan",
        branch_id=seeded["main_branch_id"],
        expected_rev=v1,
        mutate_sql=[f"DELETE FROM plans WHERE version_id = '{v2}'"],
    )
    # (e) Cycle v2 <-> v3 with baseline INSIDE the cycle (v2)!
    _run_unprovable_case(
        "cycle_inside_v2",
        branch_id=seeded["main_branch_id"],
        expected_rev=v2,
        mutate_sql=[f"UPDATE versions SET parent_version_id = '{v3}' WHERE id = '{v2}'"],
    )
    # (f) NULL parent_version_id appearing AFTER explicit parent_version_id on v2.
    _run_unprovable_case(
        "broken_null_parent_after_explicit",
        branch_id=seeded["main_branch_id"],
        expected_rev=v1,
        mutate_sql=[f"UPDATE versions SET parent_version_id = NULL WHERE id = '{v3}'"],
    )


def test_i06_entity_collision_and_intervening_create_delete_zero_writes(tmp_path: Path) -> None:
    """I06: Live entity -> entity_exists; intervening create+delete -> history conflict."""
    db_path = tmp_path / "entity_hist.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    r0 = seeded["main_head"]
    r1, live_id = _desktop_add_expense(
        db_path, version_id=r0, title="留存消费", amount="22.00", request_id="i06-live"
    )
    r2, gone_id = _desktop_add_expense(
        db_path, version_id=r1, title="先建后删消费", amount="33.00", request_id="i06-gone"
    )
    r3 = _desktop_delete_expense(db_path, version_id=r2, expense_id=gone_id)
    before = _read_branch_head_state(db_path, seeded["main_branch_id"])
    assert before["head_id"] == r3

    srv = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info = srv.start()
    try:
        auth, gv = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        for op_id, eid, expected_err in (
            ("op-i06-live", live_id, "entity_exists"),
            ("op-i06-gone", gone_id, "entity_history_conflict"),
        ):
            cmd = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=op_id,
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id=eid,
                expected_revision_id=r0,
            )
            st, body = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st == 409 and body["error"] == expected_err
    finally:
        srv.stop()

    assert _read_branch_head_state(db_path, seeded["main_branch_id"]) == before


def test_i07_https_raw_body_and_canonical_size_boundaries(tmp_path: Path) -> None:
    """I07: 70KiB padded JSON + 129-char rev commits; >128KiB -> 413; >64KiB c14n -> 400."""
    db_path = tmp_path / "size_bounds.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    # Rename head version to a legal 129-char revision ID, then advance once more via desktop edit.
    rev_129 = "rev-" + ("x" * 125)
    assert len(rev_129) == 129
    old_head = seeded["main_head"]
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE versions SET id = ? WHERE id = ?", (rev_129, old_head))
        conn.execute("UPDATE plans SET version_id = ? WHERE version_id = ?", (rev_129, old_head))
        conn.commit()
    r_after = _desktop_edit_itinerary(
        db_path, version_id=rev_129, activity_id=seeded["day1_activity_id"], new_title="129位后行程"
    )

    compact_cmd = _build_create_cmd(
        dataset_id=seeded["dataset_id"],
        source_device_id="mobile-dev-1",
        operation_id="op-i07-padded",
        travel_id=seeded["travel_id"],
        branch_id=seeded["main_branch_id"],
        entity_id="exp-i07-padded",
        expected_revision_id=rev_129,
        title="空白边界消费",
        amount_cents=5920,
    )
    padded_70kb = (b" " * 70000) + compact_cmd + (b"\n" * 32)
    assert MAX_CANONICAL_BYTES < len(padded_70kb) < MAX_RAW_BODY_BYTES

    over_128kb = (b" " * (MAX_RAW_BODY_BYTES + 1)) + compact_cmd
    over_64kb_canonical = _build_create_cmd(
        dataset_id=seeded["dataset_id"],
        source_device_id="mobile-dev-1",
        operation_id="op-i07-bigc14n",
        travel_id=seeded["travel_id"],
        branch_id=seeded["main_branch_id"],
        entity_id="exp-i07-bigc14n",
        expected_revision_id=rev_129,
        notes="a" * 66000,
    )
    assert MAX_CANONICAL_BYTES < len(over_64kb_canonical) < MAX_RAW_BODY_BYTES

    usd_doc = json.loads(compact_cmd.decode("utf-8"))
    usd_doc["operation"]["operation_id"] = "op-i07-usd"
    usd_doc["target"]["entity_id"] = "exp-i07-usd"
    usd_doc["expected_revision_id"] = r_after
    usd_doc["payload"]["currency"] = "USD"
    usd_cmd = json.dumps(usd_doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    padded_70kb_at_head_doc = json.loads(compact_cmd.decode("utf-8"))
    padded_70kb_at_head_doc["operation"]["operation_id"] = "op-i07-leg-70kb"
    padded_70kb_at_head_doc["target"]["entity_id"] = "exp-i07-leg-70kb"
    padded_70kb_at_head_doc["expected_revision_id"] = r_after
    padded_70kb_at_head = (b" " * 70000) + json.dumps(
        padded_70kb_at_head_doc, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    padded_70kb_lookup = (b" " * 70000) + _build_lookup_query(
        dataset_id=seeded["dataset_id"],
        source_device_id="mobile-dev-1",
        operation_id="op-i07-padded",
    )
    padded_70kb_patch_body = (b" " * 70000) + b"{}"

    before_compat = _read_branch_head_state(db_path, seeded["main_branch_id"])

    srv = ForegroundPairingServer(
        state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
    )
    info = srv.start()
    try:
        auth, gv = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        # 0. Legacy & existing patch endpoints MUST preserve 64KiB / 400 behavior even when
        #    enable_expense_create_v020=True!
        for legacy_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: "0.1.0"}):
            # Non-CNY on legacy 0.1.0 -> HTTP 400 (NOT 422!).
            st_u, body_u = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=usd_cmd,
                headers={**auth, "X-Exchange-Grant-Version": gv, **legacy_hdr},
            )
            assert st_u == 400 and body_u == {"ok": False, "error": "unsupported_capability"}

            # >64KiB whitespace-padded create on legacy 0.1.0 -> HTTP 400 invalid_body (zero write).
            st_l70, body_l70 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=padded_70kb_at_head,
                headers={**auth, "X-Exchange-Grant-Version": gv, **legacy_hdr},
            )
            assert st_l70 == 400 and body_l70 == {"ok": False, "error": "invalid_body"}

            # >64KiB whitespace-padded lookup on legacy 0.1.0 -> HTTP 400 invalid_body.
            st_q70, body_q70 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=padded_70kb_lookup,
                headers={**auth, "X-Exchange-Grant-Version": gv, **legacy_hdr},
            )
            assert st_q70 == 400 and body_q70 == {"ok": False, "error": "invalid_body"}

        # Existing patch pull & confirm endpoints retain 64KiB limit & 400 invalid_body even if
        # X-Exchange-Expense-Create-Version is sent!
        for patch_route in ("/exchange/expense-patch/pull", "/exchange/expense-patch/confirm"):
            for hdr_extra in ({}, {EXPENSE_CREATE_VERSION_HEADER: V020_C2}):
                st_p70, body_p70 = pinned_https_request(
                    host,
                    port,
                    "POST",
                    patch_route,
                    expected_cert_sha256=pin,
                    raw_body=padded_70kb_patch_body,
                    headers={**auth, "X-Exchange-Grant-Version": gv, **hdr_extra},
                )
                assert st_p70 == 400 and body_p70 == {"ok": False, "error": "invalid_body"}

        # Candidate 0.2.0-candidate.2 non-CNY -> HTTP 422 unsupported_capability (zero writes).
        st_u2, body_u2 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=usd_cmd,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_u2 == 422 and body_u2["error"] == "unsupported_capability"
        assert _read_branch_head_state(db_path, seeded["main_branch_id"]) == before_compat

        # 1. >128KiB raw body on candidate path -> HTTP 413 payload_too_large (repeatedly readable
        #    on Windows & POSIX, both create & lookup, zero writes).
        over_200kb = (b" " * 200000) + compact_cmd
        over_128kb_lookup = (b" " * (MAX_RAW_BODY_BYTES + 1)) + _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i07-padded",
        )
        for route, body_bytes in (
            ("/exchange/expense-create", over_128kb),
            ("/exchange/expense-create", over_128kb),
            ("/exchange/expense-create", over_200kb),
            ("/exchange/receipt-lookup", over_128kb_lookup),
        ):
            st_413, body_413 = pinned_https_request(
                host,
                port,
                "POST",
                route,
                expected_cert_sha256=pin,
                raw_body=body_bytes,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_413 == 413
            assert body_413 == {
                "ok": False,
                "error": "payload_too_large",
                "max_raw_body_bytes": MAX_RAW_BODY_BYTES,
            }

        # 1b. Stalled 10 MiB oversize request (headers + 256B only): client immediately reads full
        #     413 JSON AND server handler exits within bounded wait time even if client stays open.
        import http.client
        import socket
        import ssl
        import time

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw_s = socket.create_connection((host, port), timeout=5.0)
        tls_s = ctx.wrap_socket(raw_s, server_hostname=host)
        try:
            stall_hdrs = (
                f"POST /exchange/expense-create HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Authorization: {auth['Authorization']}\r\n"
                f"X-Device-Id: {auth['X-Device-Id']}\r\n"
                f"X-Exchange-Grant-Version: {gv}\r\n"
                f"{EXPENSE_CREATE_VERSION_HEADER}: {V020_C2}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: 10485760\r\n"
                f"\r\n"
            ).encode("ascii") + (b" " * 256)
            t_stall = time.monotonic()
            tls_s.sendall(stall_hdrs)
            resp_stall = http.client.HTTPResponse(tls_s)
            resp_stall.begin()
            stall_payload = json.loads(resp_stall.read().decode("utf-8"))
            assert resp_stall.status == 413
            assert stall_payload == {
                "ok": False,
                "error": "payload_too_large",
                "max_raw_body_bytes": MAX_RAW_BODY_BYTES,
            }
            # Even while client keeps socket open without sending the remaining ~10 MiB, server
            # stops waiting within its bounded deadline.
            assert srv.lan_server is not None
            assert srv.lan_server.wait_active_requests(timeout=2.0, exclude_current=False)
            assert (time.monotonic() - t_stall) < 2.0
        finally:
            tls_s.close()

        # 1c. Continuous 1 MiB flood: server caps bytes drained, does not stall, keeps zero writes.
        raw_f = socket.create_connection((host, port), timeout=5.0)
        tls_f = ctx.wrap_socket(raw_f, server_hostname=host)
        try:
            flood_total = 1024 * 1024
            flood_hdrs = (
                f"POST /exchange/expense-create HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Authorization: {auth['Authorization']}\r\n"
                f"X-Device-Id: {auth['X-Device-Id']}\r\n"
                f"X-Exchange-Grant-Version: {gv}\r\n"
                f"{EXPENSE_CREATE_VERSION_HEADER}: {V020_C2}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {flood_total}\r\n"
                f"\r\n"
            ).encode("ascii")
            tls_f.sendall(flood_hdrs)
            sent_flood = 0
            chunk_16k = b" " * 16384
            write_aborted = False
            while sent_flood < flood_total:
                try:
                    tls_f.sendall(chunk_16k)
                    sent_flood += len(chunk_16k)
                except (OSError, ssl.SSLError):
                    write_aborted = True
                    break
            assert srv.lan_server is not None
            assert srv.lan_server.wait_active_requests(timeout=2.0, exclude_current=False)
            # Either the server closed before accepting the full 1 MiB, or it closed cleanly right
            # after its bounded drain cap while kernel buffers absorbed the remainder.
            assert write_aborted or sent_flood == flood_total
        finally:
            tls_f.close()

        assert _read_branch_head_state(db_path, seeded["main_branch_id"]) == before_compat

        # 2. <=128KiB raw body but >64KiB canonical -> HTTP 400 canonical_bytes (zero writes).
        st_400, body_400 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=over_64kb_canonical,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_400 == 400 and body_400["error"] == "canonical_bytes"
        assert _read_branch_head_state(db_path, seeded["main_branch_id"]) == before_compat

        # 3. 70KiB padded raw JSON with 129-char rev ID -> 200 ancestor_append!
        st_ok, body_ok = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=padded_70kb,
            headers={
                **auth,
                "X-Exchange-Grant-Version": gv,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_ok == 200 and body_ok["ok"] is True
        assert body_ok["receipt"]["base_revision_id"] == rev_129
        assert body_ok["receipt"]["applied_onto_revision_id"] == r_after
        r_res = body_ok["receipt"]["result_revision_id"]

        # 4. Compact replay under 0.1.0 matches the EXACT same operation (replayed: true).
        st_rp, body_rp = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=compact_cmd,
            headers={**auth, "X-Exchange-Grant-Version": gv},
        )
        assert st_rp == 200 and body_rp["replayed"] is True
        assert body_rp["receipt"]["result_revision_id"] == r_res
    finally:
        srv.stop()


def test_i08_desktop_patch_first_then_mobile_append_patch_still_deliverable(
    tmp_path: Path,
) -> None:
    """I08: Desktop patches E1 (R0->R1), THEN mobile submits TWO offline creates E2 & E3.

    Verifies BOTH:
    - same_offline_base: E2(expected=R0)->R2 (ancestor_append) + E3(expected=R0)->R3
      (ancestor_append), and
    - chained_on_e2_result: E2(expected=R0)->R2 (ancestor_append) + E3(expected=R2)->R3
      (fast_forward while applied_onto=R2 != synced=R0).

    In both modes:
    - Snapshot permissions remain OFF throughout.
    - Simulated HTTPS reply drop on E3 + full server reopen + pinned lookup + original-bytes retry
      guarantees E2 and E3 each commit ONCE.
    - Mobile distinguishes commit receipt from synced_desktop_revision_id (kept at R0 until P1
      applies), pulls/applies/confirms P1(R0->R1) via real expense-patch-candidate.2 replica,
      walks recorded bridges R1->R2->R3, and confirms a follow-up patch P2(R3->R4) on E3.
    """
    for mode in ("same_offline_base", "chained_on_e2_result"):
        case_dir = tmp_path / mode
        case_dir.mkdir()
        db_path = case_dir / "patch_then_append.sqlite"
        state_dir = case_dir / "state"
        mobile_db = case_dir / "mobile_replica.sqlite"
        seeded = _seed_normal_app_source_db(db_path)

        # Step 1: Mobile creates E1 (17.23 CNY) and confirms at R0.
        srv = ForegroundPairingServer(
            state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
        )
        info = srv.start()
        try:
            auth, gv = _pair_and_bind(
                srv,
                info,
                dataset_id=seeded["dataset_id"],
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                can_read_expense_snapshot=False,
                can_read_itinerary_snapshot=False,
            )
            host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

            cmd_e1 = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-i08-{mode}-e1",
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id="exp-i08-e1",
                expected_revision_id=seeded["main_head"],
                title="旧消费船票",
                amount_cents=1723,
            )
            st_e1, body_e1 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd_e1,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_e1 == 200 and body_e1["receipt"]["merge_mode"] == "fast_forward"
            r0 = body_e1["receipt"]["result_revision_id"]

            # Initialize mobile replica synced to R0 with E1=1723.
            init_mobile_replica(
                mobile_db,
                defaults={
                    "dataset_id": seeded["dataset_id"],
                    "travel_id": seeded["travel_id"],
                    "branch_id": seeded["main_branch_id"],
                    "initial_local_revision_id": "m-rev-1",
                    "initial_synced_desktop_revision_id": r0,
                    "initial_expense": {
                        "id": "exp-i08-e1",
                        "title": "旧消费船票",
                        "amount_cents": 1723,
                        "currency": "CNY",
                        "paid_on": None,
                        "category": "meal",
                        "notes": "",
                        "updated_at": "2026-12-08T11:00:00+00:00",
                    },
                },
            )

            # Step 2: Desktop corrects E1 (17.23 -> 21.50) via real normal-app PUT -> R1 + P1.
            r1 = _desktop_edit_expense_amount(
                db_path, version_id=r0, expense_id="exp-i08-e1", new_amount="21.50"
            )
            st_after_p1 = _read_branch_head_state(db_path, seeded["main_branch_id"])
            assert st_after_p1["head_id"] == r1
            assert len(st_after_p1["outbound"]) == 1
            p1_row = st_after_p1["outbound"][0]
            assert p1_row["expected_revision_id"] == r0
            assert p1_row["source_revision_id"] == r1
            assert p1_row["delivery_state"] == "unsent"

            # Step 3: Mobile (offline at R0) submits FIRST offline create E2 (35.00, expected=R0).
            cmd_e2 = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-i08-{mode}-e2",
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id="exp-i08-e2",
                expected_revision_id=r0,
                title="离线新增龙井茶",
                amount_cents=3500,
            )
            st_e2, body_e2 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd_e2,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_e2 == 200, (mode, body_e2)
            e2_rcpt = body_e2["receipt"]
            assert e2_rcpt["receipt_format"] == "v0.2.0"
            assert e2_rcpt["merge_mode"] == "ancestor_append"
            assert e2_rcpt["base_revision_id"] == r0
            assert e2_rcpt["applied_onto_revision_id"] == r1
            r2 = e2_rcpt["result_revision_id"]

            # Step 4: Mobile submits SECOND offline create E3 (18.00) with reply dropped!
            e3_expected = r0 if mode == "same_offline_base" else r2
            e3_expected_mode = "ancestor_append" if mode == "same_offline_base" else "fast_forward"
            cmd_e3 = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-i08-{mode}-e3",
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id="exp-i08-e3",
                expected_revision_id=e3_expected,
                title="离线新增定胜糕",
                amount_cents=1800,
            )
            _, _, e3_sha = canonicalize_exchange_intent(cmd_e3, "control")
            assert srv.exchange_bridge is not None
            srv.exchange_bridge.arm_fault_once("after_commit_before_reply")
            dropped = False
            try:
                pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-create",
                    expected_cert_sha256=pin,
                    raw_body=cmd_e3,
                    headers={
                        **auth,
                        "X-Exchange-Grant-Version": gv,
                        EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                    },
                )
            except Exception:
                dropped = True
            assert dropped
        finally:
            srv.stop()

        # Step 5: Full server reopen; mobile recovers E3 via lookup + original-bytes retry (once!).
        srv_mid = ForegroundPairingServer(
            state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
        )
        info_mid = srv_mid.start()
        try:
            host, port, pin = (
                str(info_mid["lan_host"]),
                int(info_mid["lan_port"]),
                str(info_mid["cert_sha256"]),
            )
            q_e3 = _build_lookup_query(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-i08-{mode}-e3",
            )
            st_lu3, body_lu3 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=q_e3,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_lu3 == 200 and body_lu3["state"] == "committed"
            e3_rcpt = body_lu3["receipt"]
            assert e3_rcpt["intent_sha256"] == e3_sha
            assert e3_rcpt["receipt_format"] == "v0.2.0"
            assert e3_rcpt["merge_mode"] == e3_expected_mode
            assert e3_rcpt["base_revision_id"] == e3_expected
            assert e3_rcpt["applied_onto_revision_id"] == r2
            r3 = e3_rcpt["result_revision_id"]

            # Retry exact original bytes of BOTH E2 and E3 -> replayed: true, zero duplicates!
            for raw_cmd, expected_rcpt in ((cmd_e2, e2_rcpt), (cmd_e3, e3_rcpt)):
                st_rp, body_rp = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-create",
                    expected_cert_sha256=pin,
                    raw_body=raw_cmd,
                    headers={
                        **auth,
                        "X-Exchange-Grant-Version": gv,
                        EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                    },
                )
                assert st_rp == 200 and body_rp["replayed"] is True
                assert body_rp["receipt"] == expected_rcpt

            # Step 6: Mobile confirms E2 & E3 locally (clearing pending_operations!) while keeping
            # synced_desktop_revision_id at R0 (applied_onto != synced for BOTH, even when E3 is
            # fast_forward on R2!), and records bridges {R1 -> R2, R2 -> R3}.
            synced_cursor = r0
            assert e2_rcpt["applied_onto_revision_id"] != synced_cursor
            assert e3_rcpt["applied_onto_revision_id"] != synced_cursor
            with closing(sqlite3.connect(mobile_db)) as mconn:
                for eid, title, cents in (
                    ("exp-i08-e2", "离线新增龙井茶", 3500),
                    ("exp-i08-e3", "离线新增定胜糕", 1800),
                ):
                    mconn.execute(
                        "INSERT INTO expenses(dataset_id, travel_id, branch_id, entity_id, title, "
                        "amount_cents, currency, paid_on, category, notes, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,NULL,?,?,?)",
                        (
                            seeded["dataset_id"],
                            seeded["travel_id"],
                            seeded["main_branch_id"],
                            eid,
                            title,
                            cents,
                            "CNY",
                            "meal",
                            "",
                            "2026-12-08T12:00:00+00:00",
                        ),
                    )
                mconn.commit()
            bridges = {
                e2_rcpt["applied_onto_revision_id"]: e2_rcpt["result_revision_id"],
                e3_rcpt["applied_onto_revision_id"]: e3_rcpt["result_revision_id"],
            }

            # Step 7: Mobile pulls desktop's unconfirmed patch P1(R0 -> R1) over real HTTPS!
            st_pull, body_pull = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                raw_body=b"{}",
                headers={**auth, "X-Exchange-Grant-Version": gv},
            )
            assert st_pull == 200 and len(body_pull["items"]) == 1
            pulled_p1 = body_pull["items"][0]
            assert pulled_p1["expected_revision_id"] == r0
            assert pulled_p1["source_revision_id"] == r1

            # Step 8: Mobile applies P1 via real expense-patch-candidate.2 executor -> SUCCEEDS!
            patch_scope = PatchScope(
                dataset_id=seeded["dataset_id"],
                authorized_devices=frozenset({pulled_p1["source_device_id"]}),
                authorized_targets=frozenset({(seeded["travel_id"], seeded["main_branch_id"])}),
            )
            p1_apply_res = apply_desktop_patch(
                mobile_db,
                pulled_p1["raw_command_json"].encode("utf-8"),
                scope=patch_scope,
            )
            assert p1_apply_res["ok"] is True and p1_apply_res["state"] == "committed"
            assert p1_apply_res["receipt"]["effect"] == "changed"
            assert p1_apply_res["receipt"]["synced_desktop_revision_id"] == r1

            # Step 9: Mobile confirms P1 over real HTTPS -> desktop marks P1 confirmed!
            st_cf, body_cf = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=pin,
                body=p1_apply_res,
                headers={**auth, "X-Exchange-Grant-Version": gv},
            )
            assert st_cf == 200 and body_cf["confirmed"] is True

            # Step 10: Mobile walks recorded bridges R1 -> R2 -> R3!
            synced_cursor = str(p1_apply_res["receipt"]["synced_desktop_revision_id"])
            while synced_cursor in bridges:
                synced_cursor = bridges[synced_cursor]
            assert synced_cursor == r3
            with closing(sqlite3.connect(mobile_db)) as mconn:
                mconn.execute(
                    "UPDATE branch_state SET synced_desktop_revision_id = ? "
                    "WHERE dataset_id = ? AND travel_id = ? AND branch_id = ?",
                    (
                        synced_cursor,
                        seeded["dataset_id"],
                        seeded["travel_id"],
                        seeded["main_branch_id"],
                    ),
                )
                mconn.commit()
        finally:
            srv_mid.stop()

        # Step 11: Reopen server & verify follow-up desktop correction P2 on E3 (R3 -> R4) works!
        r4 = _desktop_edit_expense_amount(
            db_path, version_id=r3, expense_id="exp-i08-e3", new_amount="22.00"
        )
        srv2 = ForegroundPairingServer(
            state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
        )
        info2 = srv2.start()
        try:
            host, port, pin = (
                str(info2["lan_host"]),
                int(info2["lan_port"]),
                str(info2["cert_sha256"]),
            )
            st_pull2, body_pull2 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                raw_body=b"{}",
                headers={**auth, "X-Exchange-Grant-Version": gv},
            )
            assert st_pull2 == 200 and len(body_pull2["items"]) == 1
            pulled_p2 = body_pull2["items"][0]
            assert pulled_p2["expected_revision_id"] == r3
            assert pulled_p2["source_revision_id"] == r4

            p2_res = apply_desktop_patch(
                mobile_db,
                pulled_p2["raw_command_json"].encode("utf-8"),
                scope=PatchScope(
                    dataset_id=seeded["dataset_id"],
                    authorized_devices=frozenset({pulled_p2["source_device_id"]}),
                    authorized_targets=frozenset({(seeded["travel_id"], seeded["main_branch_id"])}),
                ),
            )
            assert p2_res["ok"] is True and p2_res["receipt"]["synced_desktop_revision_id"] == r4
            st_cf2, body_cf2 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=pin,
                body=p2_res,
                headers={**auth, "X-Exchange-Grant-Version": gv},
            )
            assert st_cf2 == 200 and body_cf2["confirmed"] is True
        finally:
            srv2.stop()

        desk_final = _read_branch_head_state(db_path, seeded["main_branch_id"])
        assert desk_final["head_id"] == r4
        assert desk_final["receipt_count"] == 3  # E1, E2, E3 each committed exactly once
        assert {e["id"]: e["amount_cents"] for e in desk_final["expenses"]} == {
            seeded["init_expense_id"]: 15000,
            "exp-i08-e1": 2150,
            "exp-i08-e2": 3500,
            "exp-i08-e3": 2200,
        }
        assert all(row["delivery_state"] == "confirmed" for row in desk_final["outbound"])
        assert len(desk_final["outbound"]) == 2

        with closing(sqlite3.connect(mobile_db)) as mconn:
            mconn.row_factory = sqlite3.Row
            m_exps = {
                r["entity_id"]: r["amount_cents"]
                for r in mconn.execute("SELECT entity_id, amount_cents FROM expenses").fetchall()
            }
            m_sync = mconn.execute(
                "SELECT synced_desktop_revision_id FROM branch_state"
            ).fetchone()["synced_desktop_revision_id"]
        assert m_exps == {"exp-i08-e1": 2150, "exp-i08-e2": 3500, "exp-i08-e3": 2200}
        assert m_sync == r4


def test_i09_unorderable_outbound_patch_defers_merge_and_preserves_both_pending(
    tmp_path: Path,
) -> None:
    """I09: Unconfirmed patch separated by non-patch edit defers merge with 409 and zero writes."""
    for case_kind in (
        "itinerary_before_patch",
        "itinerary_after_patch",
        "itinerary_between_two_creates_with_pending_patch",
    ):
        case_dir = tmp_path / case_kind
        case_dir.mkdir()
        db_path = case_dir / "source.sqlite"
        state_dir = case_dir / "state"
        seeded = _seed_normal_app_source_db(db_path)

        srv = ForegroundPairingServer(
            state_dir, trip_db=db_path, allow_source_sync=True, enable_expense_create_v020=True
        )
        info = srv.start()
        try:
            auth, gv = _pair_and_bind(
                srv,
                info,
                dataset_id=seeded["dataset_id"],
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
            )
            host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

            # Seed mobile expense E1 confirmed at R0.
            cmd_e1 = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-{case_kind}-e1",
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id=f"exp-{case_kind}-e1",
                expected_revision_id=seeded["main_head"],
                title="旧消费",
                amount_cents=1723,
            )
            st_e1, body_e1 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd_e1,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_e1 == 200
            r0 = body_e1["receipt"]["result_revision_id"]

            if case_kind == "itinerary_before_patch":
                r1 = _desktop_edit_itinerary(
                    db_path,
                    version_id=r0,
                    activity_id=seeded["day1_activity_id"],
                    new_title="先改行程再更正",
                )
                r2 = _desktop_edit_expense_amount(
                    db_path, version_id=r1, expense_id=f"exp-{case_kind}-e1", new_amount="21.50"
                )
            elif case_kind == "itinerary_after_patch":
                r1 = _desktop_edit_expense_amount(
                    db_path, version_id=r0, expense_id=f"exp-{case_kind}-e1", new_amount="21.50"
                )
                r2 = _desktop_edit_itinerary(
                    db_path,
                    version_id=r1,
                    activity_id=seeded["day1_activity_id"],
                    new_title="先更正再改行程",
                )
            else:
                # Desktop patches E1 (R0->R1), mobile appends first create E2 (R1->R2), THEN
                # desktop edits itinerary (R2->R3) while P1 is STILL unconfirmed; mobile's second
                # create E3(R0) MUST be deferred with 409 outbound_patch_order_conflict!
                r1 = _desktop_edit_expense_amount(
                    db_path, version_id=r0, expense_id=f"exp-{case_kind}-e1", new_amount="21.50"
                )
                cmd_first = _build_create_cmd(
                    dataset_id=seeded["dataset_id"],
                    source_device_id="mobile-dev-1",
                    operation_id=f"op-{case_kind}-first",
                    travel_id=seeded["travel_id"],
                    branch_id=seeded["main_branch_id"],
                    entity_id=f"exp-{case_kind}-first",
                    expected_revision_id=r0,
                    title="第一笔离线消费",
                    amount_cents=1200,
                )
                st_f, body_f = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-create",
                    expected_cert_sha256=pin,
                    raw_body=cmd_first,
                    headers={
                        **auth,
                        "X-Exchange-Grant-Version": gv,
                        EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                    },
                )
                assert st_f == 200
                r_first = body_f["receipt"]["result_revision_id"]
                r2 = _desktop_edit_itinerary(
                    db_path,
                    version_id=r_first,
                    activity_id=seeded["day1_activity_id"],
                    new_title="两笔新增之间改行程",
                )

            before = _read_branch_head_state(db_path, seeded["main_branch_id"])
            assert before["head_id"] == r2
            assert len(before["outbound"]) == 1
            p1_op_id = before["outbound"][0]["operation_id"]

            # Mobile submits E2(expected=R0) -> MUST defer with 409 outbound_patch_order_conflict!
            cmd_e2 = _build_create_cmd(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id=f"op-{case_kind}-e2",
                travel_id=seeded["travel_id"],
                branch_id=seeded["main_branch_id"],
                entity_id=f"exp-{case_kind}-e2",
                expected_revision_id=r0,
                title="延后合并消费",
                amount_cents=3500,
            )
            st_e2, body_e2 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=cmd_e2,
                headers={
                    **auth,
                    "X-Exchange-Grant-Version": gv,
                    EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                },
            )
            assert st_e2 == 409, (case_kind, st_e2, body_e2)
            assert body_e2["error"] == "outbound_patch_order_conflict"
            assert body_e2["current_revision_id"] == r2
            assert body_e2["blocking_outbound_operation_ids"] == [p1_op_id]
        finally:
            srv.stop()

        # Zero writes: head, expenses, receipts, and unsent outbound patch all untouched.
        after = _read_branch_head_state(db_path, seeded["main_branch_id"])
        assert after == before
        assert after["outbound"][0]["delivery_state"] == "unsent"


def test_i10_write_lock_busy_lookup_commit_and_rollback(tmp_path: Path) -> None:
    """I10: Active write lock -> 200 unknown/storage_busy over HTTPS; commit vs rollback settled."""
    db_path = tmp_path / "busy_https.sqlite"
    state_dir = tmp_path / "state"
    seeded = _seed_normal_app_source_db(db_path)

    r0 = seeded["main_head"]
    _desktop_edit_itinerary(
        db_path, version_id=r0, activity_id=seeded["day1_activity_id"], new_title="锁测试行程"
    )

    locked = threading.Event()
    release = threading.Event()
    fail_mode = {"rollback": False}

    def _pause_hook(kind: str) -> None:
        if kind == "expense_create":
            locked.set()
            release.wait(timeout=15.0)
            if fail_mode["rollback"]:
                raise RuntimeError("simulated_crash_before_commit")

    srv = ForegroundPairingServer(
        state_dir,
        trip_db=db_path,
        allow_source_sync=True,
        enable_expense_create_v020=True,
        before_commit_hook=_pause_hook,
    )
    info = srv.start()
    try:
        # Pair TWO devices: dev1 writes while dev2 queries (or external lock + dev1 queries).
        auth1, gv1 = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            paired_device_id="paired-1",
            source_device_id="mobile-dev-1",
        )
        auth2, gv2 = _pair_and_bind(
            srv,
            info,
            dataset_id=seeded["dataset_id"],
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            paired_device_id="paired-2",
            source_device_id="mobile-dev-2",
        )
        host, port, pin = str(info["lan_host"]), int(info["lan_port"]), str(info["cert_sha256"])

        # Case 0: External SQLite BEGIN IMMEDIATE lock -> auth1 lookup returns unknown/storage_busy.
        ext = sqlite3.connect(db_path, isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            q_ext = _build_lookup_query(
                dataset_id=seeded["dataset_id"],
                source_device_id="mobile-dev-1",
                operation_id="op-i10-ext",
            )
            for ver_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: V020_C2}):
                st_b, body_b = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/receipt-lookup",
                    expected_cert_sha256=pin,
                    raw_body=q_ext,
                    headers={**auth1, "X-Exchange-Grant-Version": gv1, **ver_hdr},
                )
                assert st_b == 200
                assert body_b["state"] == "unknown" and body_b["reason"] == "storage_busy"
        finally:
            ext.execute("ROLLBACK")
            ext.close()

        # Case 1: In-flight commit -> busy during lock, committed after.
        cmd_ok = _build_create_cmd(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i10-commit",
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            entity_id="exp-i10-commit",
            expected_revision_id=r0,
        )
        q_ok = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i10-commit",
        )
        q_dev2 = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-2",
            operation_id="op-i10-probe",
        )
        writer_res: dict[str, Any] = {}

        def _do_write(raw_cmd: bytes) -> None:
            try:
                writer_res["resp"] = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-create",
                    expected_cert_sha256=pin,
                    raw_body=raw_cmd,
                    headers={
                        **auth1,
                        "X-Exchange-Grant-Version": gv1,
                        EXPENSE_CREATE_VERSION_HEADER: V020_C2,
                    },
                    timeout=15.0,
                )
            except Exception as exc:
                writer_res["exc"] = exc

        t1 = threading.Thread(target=_do_write, args=(cmd_ok,))
        t1.start()
        assert locked.wait(timeout=10.0)
        try:
            for ver_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: V020_C2}):
                st_b, body_b = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/receipt-lookup",
                    expected_cert_sha256=pin,
                    raw_body=q_dev2,
                    headers={**auth2, "X-Exchange-Grant-Version": gv2, **ver_hdr},
                )
                assert st_b == 200
                assert body_b["state"] == "unknown" and body_b["reason"] == "storage_busy"
        finally:
            release.set()
            t1.join(timeout=15.0)

        assert writer_res["resp"][0] == 200
        st_after, body_after = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=q_ok,
            headers={
                **auth1,
                "X-Exchange-Grant-Version": gv1,
                EXPENSE_CREATE_VERSION_HEADER: V020_C2,
            },
        )
        assert st_after == 200 and body_after["state"] == "committed"
        assert body_after["receipt"]["merge_mode"] == "ancestor_append"

        # Case 2: In-flight rollback -> busy during lock, not_found_at_settled_read after!
        locked.clear()
        release.clear()
        fail_mode["rollback"] = True
        writer_res.clear()
        cmd_rb = _build_create_cmd(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i10-rb",
            travel_id=seeded["travel_id"],
            branch_id=seeded["main_branch_id"],
            entity_id="exp-i10-rb",
            expected_revision_id=r0,
        )
        q_rb = _build_lookup_query(
            dataset_id=seeded["dataset_id"],
            source_device_id="mobile-dev-1",
            operation_id="op-i10-rb",
        )
        t2 = threading.Thread(target=_do_write, args=(cmd_rb,))
        t2.start()
        assert locked.wait(timeout=10.0)
        try:
            for ver_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: V020_C2}):
                st_b, body_b = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/receipt-lookup",
                    expected_cert_sha256=pin,
                    raw_body=q_dev2,
                    headers={**auth2, "X-Exchange-Grant-Version": gv2, **ver_hdr},
                )
                assert st_b == 200
                assert body_b["state"] == "unknown" and body_b["reason"] == "storage_busy"
        finally:
            release.set()
            t2.join(timeout=15.0)

        for ver_hdr in ({}, {EXPENSE_CREATE_VERSION_HEADER: V020_C2}):
            st_nf, body_nf = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=q_rb,
                headers={**auth1, "X-Exchange-Grant-Version": gv1, **ver_hdr},
            )
            assert st_nf == 200 and body_nf["state"] == "not_found_at_settled_read"
            assert body_nf["receipt"] is None
    finally:
        srv.stop()
