"""Regression tests for grant-version-bound exchange requests (0.1.0-candidate.2).

Verifies:
1. All normative vectors and canonical digests in contracts/exchange-scope-candidate.2/.
2. All 6 business endpoints carrying X-Exchange-Grant-Version:
   - POST /exchange/expense-create
   - POST /exchange/receipt-lookup
   - GET /exchange/expense-snapshot
   - GET /exchange/itinerary-snapshot
   - POST /exchange/expense-patch/pull
   - POST /exchange/expense-patch/confirm
3. Immediate rebind A -> B, A -> B -> A non-reuse, immediate revoke, permission toggle,
   pure trip/branch rename (grant_version unchanged), service restart persistence,
   legacy pairing.sqlite migration, and backward compatibility for legacy clients
   omitting X-Exchange-Scope-Version / X-Exchange-Grant-Version.
4. Real multi-threaded concurrency linearization between LAN business requests and
   control-plane rebind / revoke operations.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from app.services.exchange_outbox import _sort_utf16
from app.services.exchange_receive import _commit_exchange_transaction
from app.services.exchange_scope import (
    EXCHANGE_SCOPE_CONTRACT_ID,
    EXCHANGE_SCOPE_CONTRACT_VERSION,
    EXCHANGE_SCOPE_CONTRACT_VERSION_V2,
    compute_scope_sha256,
    is_valid_grant_version,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop.lan_pairing import (  # noqa: E402
    ForegroundPairingServer,
    StateDirAlreadyLocked,
    compute_sas_code,
    pinned_https_request,
)

CONTRACT_V2_DIR = REPO_ROOT / "contracts" / "exchange-scope-candidate.2"
HANDOFF_SCRIPT = REPO_ROOT / "backend" / "scripts" / "exchange_trip_handoff.py"


def _init_two_trip_isolated_db(work_dir: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "init-trip",
            "--work-dir",
            str(work_dir),
            "--with-second-trip",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _edit_expense_amount(
    trip_db: Path, *, version_id: str, expense_id: str, amount: str
) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "edit-expense",
            "--database",
            str(trip_db),
            "--version-id",
            version_id,
            "--expense-id",
            expense_id,
            "--amount",
            amount,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    return out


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
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _pair_device(
    srv: ForegroundPairingServer,
    info: dict[str, Any],
    *,
    device_id: str,
    device_name: str,
) -> dict[str, str]:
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
            "device_id": device_id,
            "device_name": device_name,
            "client_nonce": nonce,
        },
    )
    assert st_req == 200
    sas = compute_sas_code(
        pairing_code=sess["pairing_code"],
        cert_sha256=pin,
        pairing_session_id=sess["pairing_session_id"],
        device_id=device_id,
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    code_app, _ = srv.coordinator.approve_request(req["request_id"], sas)
    assert code_app == 200
    st_done, done = pinned_https_request(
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
    assert st_done == 200
    return {
        "Authorization": f"Bearer {done['device_token']}",
        "X-Device-Id": device_id,
    }


def _expense_create_bytes(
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
                "category": "transport",
                "day": None,
                "activity_id": None,
                "notes": "grant-version test",
                "receipt_ids": [],
                "allow_shared_receipts": False,
                "budget_item_id": None,
                "settles_budget": False,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _receipt_lookup_bytes(*, dataset_id: str, source_device_id: str, operation_id: str) -> bytes:
    return json.dumps(
        {
            "profile": "p1-host-query-1",
            "kind": "receipt.lookup",
            "operation": {
                "dataset_id": dataset_id,
                "source_device_id": source_device_id,
                "operation_id": operation_id,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _outbound_delivery_states(trip_db: Path, branch_id: str) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(trip_db)) as db:
        rows = db.execute(
            "SELECT operation_id, delivery_state FROM exchange_outbound_operations "
            "WHERE branch_id = ? ORDER BY created_at, operation_id",
            (branch_id,),
        ).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _branch_expenses(trip_db: Path, branch_id: str) -> tuple[str, list[tuple[str, int]]]:
    with closing(sqlite3.connect(trip_db)) as db:
        row = db.execute(
            "SELECT v.id, p.itinerary FROM versions v "
            "JOIN plans p ON p.version_id = v.id "
            "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
    assert row is not None
    itinerary = json.loads(row[1] or "{}")
    expenses = [(str(e["id"]), int(e["amount_cents"])) for e in (itinerary.get("expenses") or [])]
    return str(row[0]), expenses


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


def test_contract_v2_normative_vectors_and_canonical_digests() -> None:
    """Every canonical digest and normative scope vector in candidate.2 matches Python logic."""
    digests = json.loads((CONTRACT_V2_DIR / "canonical-digests.json").read_text(encoding="utf-8"))
    computed: dict[str, str] = {}
    for item in digests["cases"]:
        raw_obj = json.loads(item["raw_json"])
        wrapped = {
            "canonical_profile": digests["canonical_profile"],
            "channel": item["channel"],
            "intent": _sort_utf16(raw_obj),
        }
        encoded = json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sha = hashlib.sha256(encoded).hexdigest()
        assert encoded.decode("utf-8") == item["canonical_json"]
        assert encoded.hex() == item["canonical_utf8_hex"]
        assert sha == item["sha256"]
        assert compute_scope_sha256(raw_obj) == item["sha256"]
        assert is_valid_grant_version(raw_obj["grant_version"])
        computed[item["id"]] = sha

    for rel in digests["relations"]:
        vals = {computed[cid] for cid in rel["ids"]}
        if rel["relation"] == "same":
            assert len(vals) == 1
        else:
            assert len(vals) == len(rel["ids"])

    normative = json.loads((CONTRACT_V2_DIR / "normative-vectors.json").read_text(encoding="utf-8"))
    assert normative["contract_id"] == EXCHANGE_SCOPE_CONTRACT_ID
    assert normative["contract_version"] == EXCHANGE_SCOPE_CONTRACT_VERSION_V2
    assert len(normative["covered_business_routes"]) == 6
    gv01 = next(s for s in normative["scenarios"] if s["id"] == "GV01_scope_v2_bj_main")
    gv04 = next(s for s in normative["scenarios"] if s["id"] == "GV04_scope_v2_aba_non_reuse")
    assert (
        gv01["expected"]["response"]["scope"]["grant_version"]
        != gv04["expected"]["response"]["scope"]["grant_version"]
    )


def test_all_six_endpoints_rebind_aba_revoke_rename_restart_and_legacy_compat(
    tmp_path: Path,
) -> None:
    """End-to-end verification of X-Exchange-Grant-Version across all 6 business endpoints."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    bj_head = init_res["current_revision_id"]
    hz = init_res["second_trip"]
    hz_tid = hz["travel_id"]
    hz_bid = hz["main_branch_id"]
    hz_head = hz["main_revision_id"]

    paired_id = "paired-gv-device-1"
    biz_id = "biz-gv-device-1"

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])

    def _call_all_six(
        *,
        headers: dict[str, str],
        create_raw: bytes,
        lookup_raw: bytes,
        confirm_body: dict[str, Any],
    ) -> dict[str, tuple[int, dict[str, Any]]]:
        return {
            "expense_create": pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=create_raw,
                headers=headers,
            ),
            "receipt_lookup": pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=lookup_raw,
                headers=headers,
            ),
            "expense_snapshot": pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/expense-snapshot",
                expected_cert_sha256=pin,
                headers=headers,
            ),
            "itinerary_snapshot": pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/itinerary-snapshot",
                expected_cert_sha256=pin,
                headers=headers,
            ),
            "patch_pull": pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                raw_body=b"{}",
                headers=headers,
            ),
            "patch_confirm": pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=pin,
                body=confirm_body,
                headers=headers,
            ),
        }

    try:
        base_hdr = _pair_device(srv, info, device_id=paired_id, device_name="GV Phone")

        # Seed a real pending outbound patch on Trip B first (bind B -> create -> edit)
        # so we can prove Trip B's `unsent` queue is NEVER advanced when stale A requests arrive!
        st_b0, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": hz_tid,
                "branch_id": hz_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_b0 == 200
        hz_seed_create = _expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=biz_id,
            operation_id="op-gv-hz-seed-1",
            travel_id=hz_tid,
            branch_id=hz_bid,
            entity_id="hz-gv-seed-exp",
            expected_revision_id=hz_head,
            title="杭州机场大巴",
            amount_cents=2500,
        )
        st_hc, res_hc = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=hz_seed_create,
            headers=base_hdr,
        )
        assert st_hc == 200
        hz_head = res_hc["receipt"]["result_revision_id"]
        hz_edit = _edit_expense_amount(
            trip_db, version_id=hz_head, expense_id="hz-gv-seed-exp", amount="28.00"
        )
        hz_head = hz_edit["version_id"]
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # 1. Bind device to Trip A (北京三日游 / 主方案) -> observe v1 compat & v2 grant_version!
        st_a1, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": bj_tid,
                "branch_id": bj_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_a1 == 200

        # Legacy v1 scope call (omitted header) stays exact 0.1.0-candidate.1 without grant_version.
        st_v1, body_v1 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=base_hdr
        )
        assert st_v1 == 200
        assert body_v1["contract_version"] == EXCHANGE_SCOPE_CONTRACT_VERSION
        assert "grant_version" not in body_v1["scope"]

        # Unknown scope version fails closed with 400 unsupported_scope_version.
        st_bad_sv, body_bad_sv = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**base_hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.9"},
        )
        assert st_bad_sv == 400
        assert body_bad_sv == {"ok": False, "error": "unsupported_scope_version"}

        # v2 scope call returns monotonic grant_version covered by scope_sha256.
        v2_hdr = {**base_hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2}
        st_v2, body_v2 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_v2 == 200
        assert body_v2["contract_version"] == EXCHANGE_SCOPE_CONTRACT_VERSION_V2
        gv_a1 = body_v2["scope"]["grant_version"]
        assert is_valid_grant_version(gv_a1)
        scope_no_hash = {k: v for k, v in body_v2["scope"].items() if k != "scope_sha256"}
        assert body_v2["scope"]["scope_sha256"] == compute_scope_sha256(scope_no_hash)

        # Malformed or empty X-Exchange-Grant-Version fails closed with 400 on all 6 endpoints.
        for bad_gv in ("", "   ", "gv-bad-0", "not-valid"):
            bad_res = _call_all_six(
                headers={**base_hdr, "X-Exchange-Grant-Version": bad_gv},
                create_raw=hz_seed_create,
                lookup_raw=_receipt_lookup_bytes(
                    dataset_id=dataset_id, source_device_id=biz_id, operation_id="op-none"
                ),
                confirm_body={"ok": True},
            )
            for name, (st, bd) in bad_res.items():
                assert st == 400, (bad_gv, name)
                assert bd == {"ok": False, "error": "invalid_grant_version"}, (bad_gv, name)

        # 2. Pure trip & branch rename does NOT change grant_version; all 6 endpoints SUCCEED!
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute("UPDATE sessions SET title = ? WHERE id = ?", ("北京秋日三日游", bj_tid))
            db.execute("UPDATE branches SET title = ? WHERE id = ?", ("秋日主方案", bj_bid))
            db.commit()
        st_ren, body_ren = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_ren == 200
        assert body_ren["scope"]["travel_title"] == "北京秋日三日游"
        assert body_ren["scope"]["branch_title"] == "秋日主方案"
        assert body_ren["scope"]["grant_version"] == gv_a1

        hdr_a1 = {**base_hdr, "X-Exchange-Grant-Version": gv_a1}
        bj_create_1 = _expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=biz_id,
            operation_id="op-gv-bj-1",
            travel_id=bj_tid,
            branch_id=bj_bid,
            entity_id="bj-gv-exp-1",
            expected_revision_id=bj_head,
            title="首都机场快轨",
            amount_cents=1723,
        )
        bj_lookup_1 = _receipt_lookup_bytes(
            dataset_id=dataset_id, source_device_id=biz_id, operation_id="op-gv-bj-1"
        )
        st_c1, res_c1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=bj_create_1,
            headers=hdr_a1,
        )
        assert st_c1 == 200
        bj_head = res_c1["receipt"]["result_revision_id"]

        st_l1, res_l1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=bj_lookup_1,
            headers=hdr_a1,
        )
        assert st_l1 == 200
        assert res_l1["receipt"]["result_revision_id"] == bj_head

        st_es1, res_es1 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a1,
        )
        assert st_es1 == 200
        assert res_es1["snapshot"]["travel_title"] == "北京秋日三日游"

        st_is1, res_is1 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a1,
        )
        assert st_is1 == 200
        assert res_is1["snapshot"]["travel_title"] == "北京秋日三日游"

        # Enqueue a real outbound patch on Trip A, then pull & confirm with gv_a1!
        bj_edit_1 = _edit_expense_amount(
            trip_db, version_id=bj_head, expense_id="bj-gv-exp-1", amount="21.50"
        )
        bj_head = bj_edit_1["version_id"]
        st_p1, res_p1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=hdr_a1,
        )
        assert st_p1 == 200
        assert len(res_p1["items"]) == 1
        confirm_a1 = _confirm_body_for_pull_item(res_p1["items"][0], mobile_rev="m-rev-gv-1")
        st_cf1, res_cf1 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin,
            body=confirm_a1,
            headers=hdr_a1,
        )
        assert st_cf1 == 200
        assert res_cf1["confirmed"] is True

        # Enqueue a SECOND `unsent` outbound patch on Trip A before rebind so we can verify
        # neither Trip A's nor Trip B's `unsent` queue advances on stale requests!
        bj_edit_2 = _edit_expense_amount(
            trip_db, version_id=bj_head, expense_id="bj-gv-exp-1", amount="23.00"
        )
        bj_head = bj_edit_2["version_id"]
        assert [s for _, s in _outbound_delivery_states(trip_db, bj_bid)] == [
            "confirmed",
            "unsent",
        ]

        # 3. Immediate rebind A -> B right after scope check (gv_a1 -> gv_b2).
        st_b2, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": hz_tid,
                "branch_id": hz_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_b2 == 200
        st_v2_b, body_v2_b = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_v2_b == 200
        gv_b2 = body_v2_b["scope"]["grant_version"]
        assert gv_b2 != gv_a1

        # Stale gv_a1 MUST be rejected with 409 grant_version_mismatch on ALL 6 endpoints,
        # with ZERO business payload, ZERO ledger writes, and ZERO outbox queue advancement!
        stale_create_b = _expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=biz_id,
            operation_id="op-gv-stale-write-b",
            travel_id=hz_tid,
            branch_id=hz_bid,
            entity_id="hz-stale-exp",
            expected_revision_id=hz_head,
            title="过期请求不可写入",
            amount_cents=999,
        )
        rebind_results = _call_all_six(
            headers=hdr_a1,
            create_raw=stale_create_b,
            lookup_raw=bj_lookup_1,
            confirm_body=confirm_a1,
        )
        for name, (st, bd) in rebind_results.items():
            assert st == 409, name
            assert bd == {"ok": False, "error": "grant_version_mismatch"}, name
            assert not any(k in bd for k in ("snapshot", "receipt", "items", "scope")), name
            assert "杭州" not in json.dumps(bd, ensure_ascii=False)
        # Trip B's `unsent` outbound patch MUST stay `unsent` (NOT verification_pending!),
        # and Trip B's ledger must have zero new expenses!
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]
        assert [s for _, s in _outbound_delivery_states(trip_db, bj_bid)] == [
            "confirmed",
            "unsent",
        ]
        st_b_check, res_b_check = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers={**base_hdr, "X-Exchange-Grant-Version": gv_b2},
        )
        assert st_b_check == 200
        assert res_b_check["snapshot"]["revision_id"] == hz_head
        assert "hz-stale-exp" not in [e["id"] for e in res_b_check["snapshot"]["expenses"]]

        # 4. Rebind BACK B -> A (A -> B -> A): old gv_a1 MUST STILL FAIL across all 6 endpoints!
        st_a3, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": bj_tid,
                "branch_id": bj_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_a3 == 200
        st_v2_a3, body_v2_a3 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_v2_a3 == 200
        gv_a3 = body_v2_a3["scope"]["grant_version"]
        assert gv_a3 not in (gv_a1, gv_b2)

        stale_create_a = _expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=biz_id,
            operation_id="op-gv-aba-stale-a",
            travel_id=bj_tid,
            branch_id=bj_bid,
            entity_id="bj-aba-stale-exp",
            expected_revision_id=bj_head,
            title="ABA旧版本不可写入",
            amount_cents=888,
        )
        aba_results = _call_all_six(
            headers=hdr_a1,
            create_raw=stale_create_a,
            lookup_raw=bj_lookup_1,
            confirm_body=confirm_a1,
        )
        for name, (st, bd) in aba_results.items():
            assert st == 409, f"ABA stale gv_a1 must fail on {name}"
            assert bd == {"ok": False, "error": "grant_version_mismatch"}, name
        assert [s for _, s in _outbound_delivery_states(trip_db, bj_bid)] == [
            "confirmed",
            "unsent",
        ]

        # Fresh gv_a3 SUCCEEDS on Trip A!
        hdr_a3 = {**base_hdr, "X-Exchange-Grant-Version": gv_a3}
        st_p3, res_p3 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=hdr_a3,
        )
        assert st_p3 == 200
        assert len(res_p3["items"]) == 1
        confirm_a3 = _confirm_body_for_pull_item(res_p3["items"][0], mobile_rev="m-rev-gv-2")
        st_cf3, res_cf3 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin,
            body=confirm_a3,
            headers=hdr_a3,
        )
        assert st_cf3 == 200
        assert res_cf3["confirmed"] is True

        # 5. Permission toggle advances grant_version -> stale gv_a3 rejected!
        st_tog, _ = _control_post(
            state_dir,
            "/control/devices/itinerary-snapshot-permission",
            {"device_id": paired_id, "can_read_itinerary_snapshot": False},
        )
        assert st_tog == 200
        st_v2_a4, body_v2_a4 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_v2_a4 == 200
        gv_a4 = body_v2_a4["scope"]["grant_version"]
        assert gv_a4 not in (gv_a1, gv_b2, gv_a3)
        scope_sha_a4 = body_v2_a4["scope"]["scope_sha256"]

        st_stale_tog, bd_stale_tog = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a3,
        )
        assert st_stale_tog == 409
        assert bd_stale_tog == {"ok": False, "error": "grant_version_mismatch"}
    finally:
        srv.stop()

    # 6. Service restart preserves gv_a4 identically; valid gv_a4 and legacy client both work,
    #    while superseded gv_a1 / gv_a3 remain permanently rejected!
    srv2 = ForegroundPairingServer(state_dir, bind_host=host, port=port, trip_db=trip_db)
    info2 = srv2.start()
    try:
        assert info2["cert_sha256"] == pin
        assert info2["lan_port"] == port
        st_re, body_re = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_re == 200
        assert body_re["scope"]["grant_version"] == gv_a4
        assert body_re["scope"]["scope_sha256"] == scope_sha_a4

        # Valid gv_a4 works after restart.
        hdr_a4 = {**base_hdr, "X-Exchange-Grant-Version": gv_a4}
        st_ok_re, _ = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a4,
        )
        assert st_ok_re == 200

        # Superseded gv_a1 / gv_a3 STILL rejected after restart.
        for stale in (gv_a1, gv_b2, gv_a3):
            st_st, bd_st = pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/expense-snapshot",
                expected_cert_sha256=pin,
                headers={**base_hdr, "X-Exchange-Grant-Version": stale},
            )
            assert st_st == 409
            assert bd_st == {"ok": False, "error": "grant_version_mismatch"}

        # Legacy mobile client omitting X-Exchange-Grant-Version continues working normally!
        st_leg_snap, _ = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=base_hdr,
        )
        assert st_leg_snap == 200
        st_leg_lookup, _ = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=bj_lookup_1,
            headers=base_hdr,
        )
        assert st_leg_lookup == 200
        st_leg_pull, _ = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=base_hdr,
        )
        assert st_leg_pull == 200

        # 7. Enqueue another `unsent` outbound patch, then REVOKE immediately -> all 6 endpoints
        #    carrying gv_a4 return 403 device_revoked with zero writes & zero queue advancement!
        bj_edit_3 = _edit_expense_amount(
            trip_db, version_id=bj_head, expense_id="bj-gv-exp-1", amount="24.50"
        )
        bj_head = bj_edit_3["version_id"]
        assert _outbound_delivery_states(trip_db, bj_bid)[-1][1] == "unsent"

        st_rev, _ = _control_post(state_dir, "/control/devices/revoke", {"device_id": paired_id})
        assert st_rev == 200

        rev_results = _call_all_six(
            headers=hdr_a4,
            create_raw=stale_create_a,
            lookup_raw=bj_lookup_1,
            confirm_body=confirm_a3,
        )
        for name, (st, bd) in rev_results.items():
            assert st == 403, name
            assert bd == {"ok": False, "error": "device_revoked"}, name
            assert not any(k in bd for k in ("snapshot", "receipt", "items", "scope")), name
        assert _outbound_delivery_states(trip_db, bj_bid)[-1][1] == "unsent"

        # Re-pair + re-authorize same device_id -> allocates next monotonic seq (never reuses!).
        repaired_hdr = _pair_device(srv2, info2, device_id=paired_id, device_name="GV Phone Re")
        st_a5, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": bj_tid,
                "branch_id": bj_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_a5 == 200
        st_v2_a5, body_v2_a5 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={
                **repaired_hdr,
                "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2,
            },
        )
        assert st_v2_a5 == 200
        gv_a5 = body_v2_a5["scope"]["grant_version"]
        assert gv_a5 not in (gv_a1, gv_b2, gv_a3, gv_a4)
    finally:
        srv2.stop()


def test_legacy_pairing_db_without_grant_version_migrates_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    """Legacy pairing.sqlite missing grant_version column migrates stably and persists."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    state_dir.mkdir(parents=True, exist_ok=True)
    raw_token = "legacy-gv-token-xyz"
    token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(state_dir / "pairing.sqlite")) as db:
        db.executescript(
            """
            CREATE TABLE paired_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                token_sha256 TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
                paired_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE device_exchange_grants (
                paired_device_id TEXT PRIMARY KEY
                    REFERENCES paired_devices(device_id) ON DELETE CASCADE,
                dataset_id TEXT NOT NULL,
                source_device_id TEXT NOT NULL,
                travel_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                can_write INTEGER NOT NULL DEFAULT 1,
                can_lookup_receipt INTEGER NOT NULL DEFAULT 1,
                can_read_expense_snapshot INTEGER NOT NULL DEFAULT 0,
                can_read_itinerary_snapshot INTEGER NOT NULL DEFAULT 0,
                granted_at TEXT NOT NULL
            );
            """
        )
        db.execute(
            "INSERT INTO paired_devices VALUES (?, ?, ?, 'active', ?, NULL)",
            ("legacy-dev-1", "Legacy Phone", token_sha, now),
        )
        db.execute(
            "INSERT INTO device_exchange_grants VALUES (?, ?, ?, ?, ?, 1, 1, 1, 0, ?)",
            (
                "legacy-dev-1",
                init_res["dataset_id"],
                "legacy-biz-1",
                init_res["travel_id"],
                init_res["branch_id"],
                now,
            ),
        )
        db.commit()

    hdr = {
        "Authorization": f"Bearer {raw_token}",
        "X-Device-Id": "legacy-dev-1",
        "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2,
    }
    srv1 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info1 = srv1.start()
    try:
        st1, bd1 = pinned_https_request(
            info1["lan_host"],
            info1["lan_port"],
            "GET",
            "/exchange/scope",
            expected_cert_sha256=info1["cert_sha256"],
            headers=hdr,
        )
        assert st1 == 200
        gv_migrated = bd1["scope"]["grant_version"]
        assert is_valid_grant_version(gv_migrated)
        assert gv_migrated.endswith("-1")
    finally:
        srv1.stop()

    srv2 = ForegroundPairingServer(
        state_dir, bind_host=info1["lan_host"], port=info1["lan_port"], trip_db=trip_db
    )
    info2 = srv2.start()
    try:
        st2, bd2 = pinned_https_request(
            info2["lan_host"],
            info2["lan_port"],
            "GET",
            "/exchange/scope",
            expected_cert_sha256=info2["cert_sha256"],
            headers=hdr,
        )
        assert st2 == 200
        assert bd2["scope"]["grant_version"] == gv_migrated
    finally:
        srv2.stop()


def test_concurrent_rebind_and_revoke_linearize_with_exchange_requests(tmp_path: Path) -> None:
    """Concurrent LAN requests racing with rebind A->B never read B or advance B's outbox."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    hz = init_res["second_trip"]
    hz_tid = hz["travel_id"]
    hz_bid = hz["main_branch_id"]
    hz_head = hz["main_revision_id"]

    paired_id = "paired-race-1"
    biz_id = "biz-race-1"

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])
    try:
        base_hdr = _pair_device(srv, info, device_id=paired_id, device_name="Race Phone")

        # Seed an `unsent` outbound patch on Trip B first.
        _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": hz_tid,
                "branch_id": hz_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        st_hc, res_hc = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-race-hz-1",
                travel_id=hz_tid,
                branch_id=hz_bid,
                entity_id="hz-race-exp",
                expected_revision_id=hz_head,
                title="西湖游船",
                amount_cents=3000,
            ),
            headers=base_hdr,
        )
        assert st_hc == 200
        _edit_expense_amount(
            trip_db,
            version_id=res_hc["receipt"]["result_revision_id"],
            expense_id="hz-race-exp",
            amount="32.00",
        )
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # Bind to Trip A and capture gv_a.
        _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": bj_tid,
                "branch_id": bj_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        st_sc, bd_sc = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**base_hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_sc == 200
        gv_a = bd_sc["scope"]["grant_version"]
        hdr_a = {**base_hdr, "X-Exchange-Grant-Version": gv_a}

        barrier = threading.Barrier(7)
        results_lock = threading.Lock()
        errors: list[BaseException] = []
        snap_results: list[tuple[int, dict[str, Any]]] = []
        pull_results: list[tuple[int, dict[str, Any]]] = []
        rebind_status: list[int] = []

        def _worker_snap() -> None:
            try:
                barrier.wait(timeout=15.0)
                res = pinned_https_request(
                    host,
                    port,
                    "GET",
                    "/exchange/expense-snapshot",
                    expected_cert_sha256=pin,
                    headers=hdr_a,
                )
                with results_lock:
                    snap_results.append(res)
            except BaseException as exc:  # pragma: no cover - asserted empty below
                with results_lock:
                    errors.append(exc)

        def _worker_pull() -> None:
            try:
                barrier.wait(timeout=15.0)
                res = pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-patch/pull",
                    expected_cert_sha256=pin,
                    raw_body=b"{}",
                    headers=hdr_a,
                )
                with results_lock:
                    pull_results.append(res)
            except BaseException as exc:  # pragma: no cover - asserted empty below
                with results_lock:
                    errors.append(exc)

        def _worker_rebind() -> None:
            try:
                barrier.wait(timeout=15.0)
                st, _ = _control_post(
                    state_dir,
                    "/control/devices/bind-exchange",
                    {
                        "device_id": paired_id,
                        "dataset_id": dataset_id,
                        "source_device_id": biz_id,
                        "travel_id": hz_tid,
                        "branch_id": hz_bid,
                        "can_write": True,
                        "can_lookup_receipt": True,
                        "can_read_expense_snapshot": True,
                        "can_read_itinerary_snapshot": True,
                    },
                )
                with results_lock:
                    rebind_status.append(st)
            except BaseException as exc:  # pragma: no cover - asserted empty below
                with results_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=_worker_snap),
            threading.Thread(target=_worker_snap),
            threading.Thread(target=_worker_snap),
            threading.Thread(target=_worker_pull),
            threading.Thread(target=_worker_pull),
            threading.Thread(target=_worker_pull),
            threading.Thread(target=_worker_rebind),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            assert not t.is_alive()

        assert errors == []
        assert len(snap_results) == 3
        assert len(pull_results) == 3
        assert rebind_status == [200]
        # Every snapshot worker either read ONLY Trip A (200) or failed closed (409)!
        for st, bd in snap_results:
            if st == 200:
                assert bd["snapshot"]["travel_id"] == bj_tid
            else:
                assert st == 409
                assert bd == {"ok": False, "error": "grant_version_mismatch"}
        # Every pull worker either saw empty Trip A queue (200, items=[]) or failed closed (409)!
        for st, bd in pull_results:
            if st == 200:
                assert bd["items"] == []
            else:
                assert st == 409
                assert bd == {"ok": False, "error": "grant_version_mismatch"}
        # Crucially, Trip B's `unsent` outbound patch was NEVER touched or advanced!
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # Second concurrent race: revoke racing against Trip B snapshot & pull using gv_b!
        st_sc_b, bd_sc_b = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**base_hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_sc_b == 200
        gv_b = bd_sc_b["scope"]["grant_version"]
        hdr_b = {**base_hdr, "X-Exchange-Grant-Version": gv_b}

        barrier2 = threading.Barrier(5)
        errors2: list[BaseException] = []
        snap_results2: list[tuple[int, dict[str, Any]]] = []
        revoke_status: list[int] = []

        def _worker_snap_b() -> None:
            try:
                barrier2.wait(timeout=15.0)
                res = pinned_https_request(
                    host,
                    port,
                    "GET",
                    "/exchange/expense-snapshot",
                    expected_cert_sha256=pin,
                    headers=hdr_b,
                )
                with results_lock:
                    snap_results2.append(res)
            except BaseException as exc:  # pragma: no cover - asserted empty below
                with results_lock:
                    errors2.append(exc)

        def _worker_revoke() -> None:
            try:
                barrier2.wait(timeout=15.0)
                st, _ = _control_post(
                    state_dir, "/control/devices/revoke", {"device_id": paired_id}
                )
                with results_lock:
                    revoke_status.append(st)
            except BaseException as exc:  # pragma: no cover - asserted empty below
                with results_lock:
                    errors2.append(exc)

        threads2 = [
            threading.Thread(target=_worker_snap_b),
            threading.Thread(target=_worker_snap_b),
            threading.Thread(target=_worker_snap_b),
            threading.Thread(target=_worker_snap_b),
            threading.Thread(target=_worker_revoke),
        ]
        for t in threads2:
            t.start()
        for t in threads2:
            t.join(timeout=30.0)
            assert not t.is_alive()

        assert errors2 == []
        assert len(snap_results2) == 4
        assert revoke_status == [200]
        for st, bd in snap_results2:
            if st == 200:
                assert bd["snapshot"]["travel_id"] == hz_tid
            else:
                assert st == 403
                assert bd == {"ok": False, "error": "device_revoked"}
    finally:
        srv.stop()


def test_state_dir_cross_process_single_instance_lock_and_clean_restart(tmp_path: Path) -> None:
    """Duplicate startup on same state_dir fails cleanly without disturbing the running server."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    srv1 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info1 = srv1.start()
    host = str(info1["lan_host"])
    port = int(info1["lan_port"])
    pin = str(info1["cert_sha256"])
    try:
        hdr = _pair_device(srv1, info1, device_id="paired-lock-1", device_name="Lock Phone")
        st_bind, _ = _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-lock-1",
                "dataset_id": init_res["dataset_id"],
                "source_device_id": "biz-lock-1",
                "travel_id": init_res["travel_id"],
                "branch_id": init_res["branch_id"],
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_bind == 200
        control_before = (state_dir / "control.json").read_bytes()

        # 1. Cross-process duplicate `desktop.lan_pairing serve` MUST fail without touching srv1.
        dup_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "desktop.lan_pairing",
                "serve",
                "--state-dir",
                str(state_dir),
                "--bind",
                "127.0.0.1",
                "--port",
                "0",
                "--trip-db",
                str(trip_db),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert dup_proc.returncode != 0
        assert "state_dir_already_locked" in dup_proc.stderr

        # 2. In-process duplicate ForegroundPairingServer also raises StateDirAlreadyLocked.
        try:
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
            raise AssertionError("Expected StateDirAlreadyLocked")
        except StateDirAlreadyLocked:
            pass

        # 3. Running server #1 is completely unaffected: control.json intact, /exchange/scope 200!
        assert (state_dir / "control.json").read_bytes() == control_before
        st_ok, bd_ok = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_ok == 200
        gv1 = bd_ok["scope"]["grant_version"]
    finally:
        srv1.stop()

    # 4. After srv1 exits, restarting on exact same state_dir and port succeeds cleanly!
    srv2 = ForegroundPairingServer(state_dir, bind_host=host, port=port, trip_db=trip_db)
    info2 = srv2.start()
    try:
        assert info2["cert_sha256"] == pin
        assert info2["lan_port"] == port
        st_re, bd_re = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_re == 200
        assert bd_re["scope"]["grant_version"] == gv1
    finally:
        srv2.stop()


def test_controllable_pause_business_first_control_first_and_timeouts(tmp_path: Path) -> None:
    """Deterministic pause proofs for business-first, control-first, and wait-timeout cases."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    bj_head = init_res["current_revision_id"]
    hz = init_res["second_trip"]
    hz_tid = hz["travel_id"]
    hz_bid = hz["main_branch_id"]
    hz_head = hz["main_revision_id"]

    paired_id = "paired-pause-1"
    biz_id = "biz-pause-1"

    # Mutable pause controls shared with hooks.
    tx_pause_kind: list[str | None] = [None]
    tx_raise_error: list[bool] = [False]
    tx_entered = threading.Event()
    tx_resume = threading.Event()

    mut_pause_kind: list[str | None] = [None]
    mut_entered = threading.Event()
    mut_resume = threading.Event()

    def _before_commit(kind: str) -> None:
        if tx_pause_kind[0] == kind:
            tx_entered.set()
            assert tx_resume.wait(timeout=15.0)
            if tx_raise_error[0]:
                raise RuntimeError("simulated_rollback_before_commit")

    def _on_mutation(kind: str, _device_id: str) -> None:
        if mut_pause_kind[0] == kind:
            mut_entered.set()
            assert mut_resume.wait(timeout=15.0)

    srv = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=trip_db,
        op_timeout=10.0,
        request_lock_timeout=10.0,
        control_lock_timeout=10.0,
        before_commit_hook=_before_commit,
        mutation_hook=_on_mutation,
    )
    info = srv.start()
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])
    try:
        base_hdr = _pair_device(srv, info, device_id=paired_id, device_name="Pause Phone")
        v2_hdr = {**base_hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2}

        # Seed Trip B with a real `unsent` outbound patch.
        _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": hz_tid,
                "branch_id": hz_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        st_hc, res_hc = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-pause-hz-seed",
                travel_id=hz_tid,
                branch_id=hz_bid,
                entity_id="hz-pause-seed",
                expected_revision_id=hz_head,
                title="杭州快艇",
                amount_cents=2000,
            ),
            headers=base_hdr,
        )
        assert st_hc == 200
        hz_edit = _edit_expense_amount(
            trip_db,
            version_id=res_hc["receipt"]["result_revision_id"],
            expense_id="hz-pause-seed",
            amount="24.00",
        )
        hz_head = hz_edit["version_id"]
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # Bind to Trip A and capture gv_1.
        _control_post(
            state_dir,
            "/control/devices/bind-exchange",
            {
                "device_id": paired_id,
                "dataset_id": dataset_id,
                "source_device_id": biz_id,
                "travel_id": bj_tid,
                "branch_id": bj_bid,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        st_sc1, bd_sc1 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_sc1 == 200
        gv_1 = bd_sc1["scope"]["grant_version"]

        # --- Case 1: Business first (pause before COMMIT; rebind MUST wait until COMMIT!) ---
        tx_pause_kind[0] = "expense_create"
        tx_raise_error[0] = False
        tx_entered.clear()
        tx_resume.clear()

        biz_res: list[tuple[int, dict[str, Any]]] = []
        ctrl_res: list[tuple[int, dict[str, Any]]] = []
        t_errors: list[BaseException] = []
        ctrl_done = threading.Event()

        def _run_biz_create() -> None:
            try:
                biz_res.append(
                    pinned_https_request(
                        host,
                        port,
                        "POST",
                        "/exchange/expense-create",
                        expected_cert_sha256=pin,
                        raw_body=_expense_create_bytes(
                            dataset_id=dataset_id,
                            source_device_id=biz_id,
                            operation_id="op-pause-bj-first",
                            travel_id=bj_tid,
                            branch_id=bj_bid,
                            entity_id="bj-pause-first",
                            expected_revision_id=bj_head,
                            title="先提交消费",
                            amount_cents=1723,
                        ),
                        headers={**base_hdr, "X-Exchange-Grant-Version": gv_1},
                        timeout=15.0,
                    )
                )
            except BaseException as exc:
                t_errors.append(exc)

        def _run_ctrl_rebind() -> None:
            try:
                ctrl_res.append(
                    _control_post(
                        state_dir,
                        "/control/devices/bind-exchange",
                        {
                            "device_id": paired_id,
                            "dataset_id": dataset_id,
                            "source_device_id": biz_id,
                            "travel_id": hz_tid,
                            "branch_id": hz_bid,
                            "can_write": True,
                            "can_lookup_receipt": True,
                            "can_read_expense_snapshot": True,
                            "can_read_itinerary_snapshot": True,
                        },
                    )
                )
            except BaseException as exc:
                t_errors.append(exc)
            finally:
                ctrl_done.set()

        tb = threading.Thread(target=_run_biz_create)
        tb.start()
        assert tx_entered.wait(timeout=10.0)

        tc = threading.Thread(target=_run_ctrl_rebind)
        tc.start()
        # Rebind MUST remain blocked while business tx has not yet committed!
        assert not ctrl_done.wait(timeout=0.25)
        _, bj_before_commit = _branch_expenses(trip_db, bj_bid)
        assert "bj-pause-first" not in [eid for eid, _ in bj_before_commit]

        tx_resume.set()
        tb.join(timeout=15.0)
        tc.join(timeout=15.0)
        tx_pause_kind[0] = None
        assert t_errors == []
        assert len(biz_res) == 1 and biz_res[0][0] == 200
        assert len(ctrl_res) == 1 and ctrl_res[0][0] == 200
        bj_head, bj_after_commit = _branch_expenses(trip_db, bj_bid)
        assert ("bj-pause-first", 1723) in bj_after_commit
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # --- Case 2: Control first (rebind B -> A holds gate; stale gv_2 business waits -> 409) ---
        st_sc2, bd_sc2 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_sc2 == 200
        gv_2 = bd_sc2["scope"]["grant_version"]

        mut_pause_kind[0] = "bind_exchange"
        mut_entered.clear()
        mut_resume.clear()
        ctrl2_res: list[tuple[int, dict[str, Any]]] = []
        biz2_pull: list[tuple[int, dict[str, Any]]] = []
        biz2_create: list[tuple[int, dict[str, Any]]] = []
        t2_errors: list[BaseException] = []

        def _run_ctrl_first() -> None:
            try:
                ctrl2_res.append(
                    _control_post(
                        state_dir,
                        "/control/devices/bind-exchange",
                        {
                            "device_id": paired_id,
                            "dataset_id": dataset_id,
                            "source_device_id": biz_id,
                            "travel_id": bj_tid,
                            "branch_id": bj_bid,
                            "can_write": True,
                            "can_lookup_receipt": True,
                            "can_read_expense_snapshot": True,
                            "can_read_itinerary_snapshot": True,
                        },
                    )
                )
            except BaseException as exc:
                t2_errors.append(exc)

        def _run_stale_pull() -> None:
            try:
                biz2_pull.append(
                    pinned_https_request(
                        host,
                        port,
                        "POST",
                        "/exchange/expense-patch/pull",
                        expected_cert_sha256=pin,
                        raw_body=b"{}",
                        headers={**base_hdr, "X-Exchange-Grant-Version": gv_2},
                        timeout=15.0,
                    )
                )
            except BaseException as exc:
                t2_errors.append(exc)

        def _run_stale_create() -> None:
            try:
                biz2_create.append(
                    pinned_https_request(
                        host,
                        port,
                        "POST",
                        "/exchange/expense-create",
                        expected_cert_sha256=pin,
                        raw_body=_expense_create_bytes(
                            dataset_id=dataset_id,
                            source_device_id=biz_id,
                            operation_id="op-pause-ctrl-first-stale",
                            travel_id=hz_tid,
                            branch_id=hz_bid,
                            entity_id="hz-ctrl-first-stale",
                            expected_revision_id=hz_head,
                            title="改绑先行应被拒",
                            amount_cents=555,
                        ),
                        headers={**base_hdr, "X-Exchange-Grant-Version": gv_2},
                        timeout=15.0,
                    )
                )
            except BaseException as exc:
                t2_errors.append(exc)

        tc2 = threading.Thread(target=_run_ctrl_first)
        tc2.start()
        assert mut_entered.wait(timeout=10.0)

        tp2 = threading.Thread(target=_run_stale_pull)
        tcr2 = threading.Thread(target=_run_stale_create)
        tp2.start()
        tcr2.start()
        mut_resume.set()
        tc2.join(timeout=15.0)
        tp2.join(timeout=15.0)
        tcr2.join(timeout=15.0)
        mut_pause_kind[0] = None

        assert t2_errors == []
        assert len(ctrl2_res) == 1 and ctrl2_res[0][0] == 200
        assert biz2_pull == [(409, {"ok": False, "error": "grant_version_mismatch"})]
        assert biz2_create == [(409, {"ok": False, "error": "grant_version_mismatch"})]
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]
        _, hz_exp_after_ctrl = _branch_expenses(trip_db, hz_bid)
        assert "hz-ctrl-first-stale" not in [eid for eid, _ in hz_exp_after_ctrl]

        # --- Case 3a: Business HTTP wait times out (504) while tx paused -> rebind STILL waits
        #     until tx actually commits, then completes! ---
        assert srv.exchange_bridge is not None
        srv.exchange_bridge.op_timeout = 0.2
        st_sc3, bd_sc3 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_sc3 == 200
        gv_3 = bd_sc3["scope"]["grant_version"]

        tx_pause_kind[0] = "expense_create"
        tx_raise_error[0] = False
        tx_entered.clear()
        tx_resume.clear()

        st_504, bd_504 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-pause-timeout-commit",
                travel_id=bj_tid,
                branch_id=bj_bid,
                entity_id="bj-timeout-commit",
                expected_revision_id=bj_head,
                title="超时后实际提交",
                amount_cents=1111,
            ),
            headers={**base_hdr, "X-Exchange-Grant-Version": gv_3},
            timeout=10.0,
        )
        assert tx_entered.is_set()
        assert st_504 == 504
        assert bd_504 == {"ok": False, "error": "exchange_timeout"}

        rebind_after_504_done = threading.Event()
        rebind_after_504_res: list[tuple[int, dict[str, Any]]] = []
        t3_errors: list[BaseException] = []

        def _rebind_after_504() -> None:
            try:
                rebind_after_504_res.append(
                    _control_post(
                        state_dir,
                        "/control/devices/bind-exchange",
                        {
                            "device_id": paired_id,
                            "dataset_id": dataset_id,
                            "source_device_id": biz_id,
                            "travel_id": hz_tid,
                            "branch_id": hz_bid,
                            "can_write": True,
                            "can_lookup_receipt": True,
                            "can_read_expense_snapshot": True,
                            "can_read_itinerary_snapshot": True,
                        },
                    )
                )
            except BaseException as exc:
                t3_errors.append(exc)
            finally:
                rebind_after_504_done.set()

        tr3 = threading.Thread(target=_rebind_after_504)
        tr3.start()
        # Even AFTER HTTP returned 504, rebind MUST NOT complete while tx is still uncommitted!
        assert not rebind_after_504_done.wait(timeout=0.25)

        tx_resume.set()
        tr3.join(timeout=15.0)
        tx_pause_kind[0] = None
        assert t3_errors == []
        assert len(rebind_after_504_res) == 1 and rebind_after_504_res[0][0] == 200
        bj_head, bj_after_504 = _branch_expenses(trip_db, bj_bid)
        assert ("bj-timeout-commit", 1111) in bj_after_504
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]

        # --- Case 3b: Business HTTP wait times out (504) + tx ROLLS BACK -> revoke waits until
        #     rollback completes, zero expense persisted, outbox untouched! ---
        st_sc4, bd_sc4 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=v2_hdr
        )
        assert st_sc4 == 200
        gv_4 = bd_sc4["scope"]["grant_version"]

        # Also verify Case 3c first (control lock timeout -> 503 device_exchange_busy without
        # mutating grant!), then release rollback and verify revoke completes!
        srv.coordinator.control_lock_timeout = 0.2
        tx_pause_kind[0] = "expense_create"
        tx_raise_error[0] = True
        tx_entered.clear()
        tx_resume.clear()

        st_504_rb, bd_504_rb = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-pause-timeout-rollback",
                travel_id=hz_tid,
                branch_id=hz_bid,
                entity_id="hz-timeout-rollback",
                expected_revision_id=hz_head,
                title="超时后回滚不可入账",
                amount_cents=2222,
            ),
            headers={**base_hdr, "X-Exchange-Grant-Version": gv_4},
            timeout=10.0,
        )
        assert tx_entered.is_set()
        assert st_504_rb == 504
        assert bd_504_rb == {"ok": False, "error": "exchange_timeout"}

        # Control revoke with short 0.2s timeout returns 503 device_exchange_busy and keeps grant!
        st_busy, bd_busy = _control_post(
            state_dir, "/control/devices/revoke", {"device_id": paired_id}
        )
        assert st_busy == 503
        assert bd_busy == {"ok": False, "error": "device_exchange_busy"}
        assert srv.store.get_exchange_grant(paired_id, base_hdr["Authorization"][7:]) is not None

        # Now increase control timeout, start revoke waiting for rollback, then trigger rollback!
        srv.coordinator.control_lock_timeout = 10.0
        rev_done = threading.Event()
        rev_res: list[tuple[int, dict[str, Any]]] = []
        t4_errors: list[BaseException] = []

        def _revoke_after_rb() -> None:
            try:
                rev_res.append(
                    _control_post(state_dir, "/control/devices/revoke", {"device_id": paired_id})
                )
            except BaseException as exc:
                t4_errors.append(exc)
            finally:
                rev_done.set()

        trev = threading.Thread(target=_revoke_after_rb)
        trev.start()
        assert not rev_done.wait(timeout=0.25)

        tx_resume.set()
        trev.join(timeout=15.0)
        tx_pause_kind[0] = None
        tx_raise_error[0] = False
        assert t4_errors == []
        assert len(rev_res) == 1 and rev_res[0][0] == 200
        _, hz_after_rb = _branch_expenses(trip_db, hz_bid)
        assert "hz-timeout-rollback" not in [eid for eid, _ in hz_after_rb]
        assert [s for _, s in _outbound_delivery_states(trip_db, hz_bid)] == ["unsent"]
    finally:
        srv.stop()


def test_exchange_not_enabled_precedes_invalid_version_headers_across_all_routes(
    tmp_path: Path,
) -> None:
    """When exchange is disabled, ALL 7 /exchange/* routes return 503 even with bad headers."""
    state_dir = tmp_path / "state-no-db"
    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0)
    info = srv.start()
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])
    try:
        hdr = _pair_device(srv, info, device_id="paired-prio-1", device_name="Priority Phone")
        # 1. GET /exchange/scope with unsupported scope version -> 503 exchange_not_enabled!
        st_sc, bd_sc = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.9"},
        )
        assert st_sc == 503
        assert bd_sc == {"ok": False, "error": "exchange_not_enabled"}

        # 2. All 6 business endpoints with malformed X-Exchange-Grant-Version -> 503!
        bad_gv_hdr = {**hdr, "X-Exchange-Grant-Version": "not-valid"}
        for method, route, body in (
            ("GET", "/exchange/expense-snapshot", None),
            ("GET", "/exchange/itinerary-snapshot", None),
            ("POST", "/exchange/expense-create", b"{}"),
            ("POST", "/exchange/receipt-lookup", b"{}"),
            ("POST", "/exchange/expense-patch/pull", b"{}"),
            ("POST", "/exchange/expense-patch/confirm", b"{}"),
        ):
            st, bd = pinned_https_request(
                host,
                port,
                method,
                route,
                expected_cert_sha256=pin,
                raw_body=body,
                headers=bad_gv_hdr,
            )
            assert st == 503, route
            assert bd == {"ok": False, "error": "exchange_not_enabled"}, route

        # 3. Revoked device takes priority over exchange_not_enabled & invalid headers -> 403!
        assert srv.coordinator.revoke_device("paired-prio-1")
        st_rev, bd_rev = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.9"},
        )
        assert st_rev == 403
        assert bd_rev == {"ok": False, "error": "device_revoked"}
    finally:
        srv.stop()


def test_shutdown_drains_accepted_grant_mutations_and_confirms_rollback_before_loop_and_lock(
    tmp_path: Path,
) -> None:
    """Stop must drain accepted grant mutations & confirm tx rollback before loop/lock release.

    Part 1: An expense.create pauses before COMMIT (HTTP caller gets 504) while an accepted
    POST /control/devices/bind-exchange waits on the per-device gate. Calling srv.stop() stops
    listeners first (keeping server.lock held), cancels the stuck tx after drain timeout and
    confirms SQLite ROLLBACK, lets the already-accepted bind-exchange finish writing
    pairing.sqlite, and ONLY THEN closes the event loop and releases server.lock.

    Part 2: An accepted POST /control/devices/revoke pauses inside mutation_hook while
    srv.stop() is called. Listeners stop first, server.lock stays held and event loop stays
    open until the revoke completes, then loop closes and server.lock releases cleanly.
    """
    trip_dir = tmp_path / "trip"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"
    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    bj_head = init_res["current_revision_id"]
    hz = init_res["second_trip"]
    hz_tid = hz["travel_id"]
    hz_bid = hz["main_branch_id"]
    state_dir = tmp_path / "pairing-state"
    device_id = "paired-shutdown-grant-1"
    biz_id = "biz-shutdown-grant-1"

    # --- Part 1: paused business tx + accepted bind-exchange waiting behind it ---
    tx_entered = threading.Event()
    tx_cancelled = threading.Event()

    async def _before_commit_part1(kind: str) -> None:
        if kind == "expense_create":
            tx_entered.set()
            try:
                while True:
                    await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                tx_cancelled.set()
                raise

    srv1 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=trip_db,
        op_timeout=0.35,
        shutdown_drain_timeout=0.5,
        before_commit_hook=_before_commit_part1,
    )
    info1 = srv1.start()
    try:
        host, port, pin = str(info1["lan_host"]), int(info1["lan_port"]), str(info1["cert_sha256"])
        hdr = _pair_device(srv1, info1, device_id=device_id, device_name="Shutdown Grant Phone")
        grant_a = srv1.coordinator.bind_exchange_grant(
            paired_device_id=device_id,
            dataset_id=dataset_id,
            source_device_id=biz_id,
            travel_id=bj_tid,
            branch_id=bj_bid,
            can_write=True,
            can_lookup_receipt=True,
            can_read_expense_snapshot=True,
            can_read_itinerary_snapshot=False,
        )
        assert grant_a is not None
        gv_a = grant_a["grant_version"]

        # Trigger paused expense.create; wait until caller receives 504 exchange_timeout.
        st_to, bd_to = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-sd-grant-rollback-1",
                travel_id=bj_tid,
                branch_id=bj_bid,
                entity_id="exp-sd-grant-rollback-1",
                expected_revision_id=bj_head,
                title="停服回滚与授权变更并发",
                amount_cents=3141,
            ),
            headers={**hdr, "X-Exchange-Grant-Version": gv_a},
        )
        assert st_to == 504
        assert bd_to == {"ok": False, "error": "exchange_timeout"}
        assert tx_entered.is_set()

        # Submit an accepted bind-exchange via control HTTP while business tx holds the gate.
        rebind_out: list[tuple[int, dict[str, Any]]] = []
        rebind_err: list[BaseException] = []

        def _do_rebind() -> None:
            try:
                rebind_out.append(
                    _control_post(
                        state_dir,
                        "/control/devices/bind-exchange",
                        {
                            "device_id": device_id,
                            "dataset_id": dataset_id,
                            "source_device_id": biz_id,
                            "travel_id": hz_tid,
                            "branch_id": hz_bid,
                            "can_write": True,
                            "can_lookup_receipt": True,
                            "can_read_expense_snapshot": True,
                            "can_read_itinerary_snapshot": False,
                        },
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted empty
                rebind_err.append(exc)

        rebind_thread = threading.Thread(target=_do_rebind)
        rebind_thread.start()
        # Wait until control_server has accepted the bind-exchange handler thread.
        accept_deadline = time.monotonic() + 3.0
        assert srv1.control_server is not None
        while (
            srv1.control_server.active_request_count(exclude_current=False) == 0
            and time.monotonic() < accept_deadline
        ):
            time.sleep(0.01)
        assert srv1.control_server.active_request_count(exclude_current=False) >= 1

        # Start stop() in background and confirm server.lock stays held while draining.
        stop_report: list[dict[str, Any]] = []
        stop_err: list[BaseException] = []

        def _do_stop() -> None:
            try:
                stop_report.append(srv1.stop())
            except BaseException as exc:  # pragma: no cover - asserted empty
                stop_err.append(exc)

        stop_thread = threading.Thread(target=_do_stop)
        stop_thread.start()

        ctrl_deadline = time.monotonic() + 3.0
        while (state_dir / "control.json").exists() and time.monotonic() < ctrl_deadline:
            time.sleep(0.01)
        assert not (state_dir / "control.json").exists()
        assert stop_thread.is_alive()

        # Attempting to acquire state_dir lock right now MUST fail!
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        stop_thread.join(timeout=10.0)
        rebind_thread.join(timeout=10.0)
        assert not stop_thread.is_alive()
        assert not rebind_thread.is_alive()
        assert stop_err == []
        assert rebind_err == []
        assert tx_cancelled.is_set()
        assert len(rebind_out) == 1
        assert rebind_out[0][0] == 200
        gv_b = rebind_out[0][1]["grant"]["grant_version"]
        assert gv_b != gv_a

        # Check strict shutdown stage ordering & confirmed rollback.
        assert len(stop_report) == 1
        rep1 = stop_report[0]
        assert rep1["stage_order"] == [
            "listeners_stopped",
            "tasks_drained",
            "loop_closed",
            "lock_released",
        ]
        assert "expense_create" in rep1["exchange"]["cancelled_rolled_back"]
        assert rep1["exchange"]["inflight_remaining"] == 0
        assert rep1["exchange"]["in_transaction"] is False
        assert srv1.exchange_bridge is not None
        assert srv1.exchange_bridge._loop.is_closed()
        # Rolled-back expense MUST NOT appear in Beijing ledger!
        assert "exp-sd-grant-rollback-1" not in {
            eid for eid, _ in _branch_expenses(trip_db, bj_bid)[1]
        }
    except BaseException:
        srv1.stop()
        raise

    # --- Part 2: accepted revoke paused inside mutation_hook during stop() ---
    rev_entered = threading.Event()
    rev_release = threading.Event()

    def _mutation_hook(action: str, dev: str) -> None:
        if action == "revoke" and dev == device_id:
            rev_entered.set()
            rev_release.wait(timeout=10.0)

    srv2 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=port,
        trip_db=trip_db,
        shutdown_drain_timeout=0.3,
        mutation_hook=_mutation_hook,
    )
    srv2.start()
    try:
        # Confirm Part 1's accepted bind-exchange persisted across restart!
        st_sc, bd_sc = pinned_https_request(
            srv2.bind_host,
            srv2.lan_port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=srv2.cert_sha256,
            headers={**hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_sc == 200
        assert bd_sc["scope"]["travel_id"] == hz_tid
        assert bd_sc["scope"]["grant_version"] == gv_b

        rev_out: list[tuple[int, dict[str, Any]]] = []
        rev_err: list[BaseException] = []

        def _do_revoke() -> None:
            try:
                rev_out.append(
                    _control_post(state_dir, "/control/devices/revoke", {"device_id": device_id})
                )
            except BaseException as exc:  # pragma: no cover - asserted empty
                rev_err.append(exc)

        rev_thread = threading.Thread(target=_do_revoke)
        rev_thread.start()
        assert rev_entered.wait(timeout=5.0)

        stop2_report: list[dict[str, Any]] = []
        stop2_err: list[BaseException] = []

        def _do_stop2() -> None:
            try:
                stop2_report.append(srv2.stop())
            except BaseException as exc:  # pragma: no cover - asserted empty
                stop2_err.append(exc)

        stop2_thread = threading.Thread(target=_do_stop2)
        stop2_thread.start()

        ctrl_deadline = time.monotonic() + 3.0
        while (state_dir / "control.json").exists() and time.monotonic() < ctrl_deadline:
            time.sleep(0.01)
        assert not (state_dir / "control.json").exists()
        # Even past shutdown_drain_timeout (0.3s), accepted revoke is still running so
        # event loop MUST stay open and server.lock MUST remain held!
        time.sleep(0.45)
        assert stop2_thread.is_alive()
        assert srv2.exchange_bridge is not None
        assert not srv2.exchange_bridge._loop.is_closed()
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        # Release revoke -> finishes committing to pairing.sqlite -> loop closes -> lock releases!
        rev_release.set()
        stop2_thread.join(timeout=10.0)
        rev_thread.join(timeout=10.0)
        assert not stop2_thread.is_alive()
        assert not rev_thread.is_alive()
        assert stop2_err == []
        assert rev_err == []
        assert rev_out == [(200, {"ok": True, "device_id": device_id, "revoked": True})]
        assert srv2.exchange_bridge._loop.is_closed()
        assert stop2_report[0]["stage_order"] == [
            "listeners_stopped",
            "tasks_drained",
            "loop_closed",
            "lock_released",
        ]
    except BaseException:
        rev_release.set()
        srv2.stop()
        raise

    # Restarting a 3rd time acquires server.lock cleanly and sees the persisted revocation!
    srv3 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=port, trip_db=trip_db)
    srv3.start()
    try:
        st_rev3, bd_rev3 = pinned_https_request(
            srv3.bind_host,
            srv3.lan_port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=srv3.cert_sha256,
            headers={**hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_rev3 == 403
        assert bd_rev3 == {"ok": False, "error": "device_revoked"}
    finally:
        srv3.stop()


def test_shutdown_post_commit_pre_checkpoint_and_failed_cleanup_stop_retry(
    tmp_path: Path,
) -> None:
    """Verify post-commit pre-checkpoint shutdown telemetry AND failed-cleanup stop() retries.

    Part 1 (committed, checkpoint not yet updated):
    - Pause expense.create inside after_commit_hook (AFTER SQLite COMMIT, BEFORE checkpoint update).
    - Caller gets 504; srv.stop() cancels the post-commit task after drain timeout.
    - Report MUST distinguish task cancellation (cancelled_tasks) from rollback
      (cancelled_rolled_back == [], rolled_back_transactions == [],
       cancelled_after_commit == ["expense_create"], tx_status == "committed",
       checkpoint_updated == False).
    - After restart, receipt-lookup finds the original committed receipt, replay returns
      replayed=True and fills checkpoint_id, and the expense appears ONCE in the ledger.

    Part 2 (server cleanup failure -> repeated stop() must reflect real status & keep lock):
    - Mode A: stuck accepted grant mutation exceeds handler_wait_timeout -> 1st & 2nd stop()
      BOTH raise RuntimeError (never returning {}), report ok=False/completed=False/lock_held=True/
      loop_closed=False, and block new instances with StateDirAlreadyLocked; after unblocking,
      3rd stop() succeeds, 4th stop() returns the completed report, and new instance takes over.
    - Mode B: slow rollback resists cancel past cancel_wait_timeout -> 1st & 2nd stop() BOTH
      raise RuntimeError with inflight_remaining==1 and lock_held=True; once rollback finishes,
      3rd stop() succeeds with cancelled_rolled_back == ["expense_create"], zero rolled-back
      expense in ledger, and new instance takes over cleanly.
    """
    trip_dir = tmp_path / "trip"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"
    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    bj_head = init_res["current_revision_id"]
    state_dir = tmp_path / "pairing-state"
    device_id = "paired-postcommit-retry-1"
    biz_id = "biz-postcommit-retry-1"

    # --- Part 1: expense COMMITTED, checkpoint NOT yet updated ---
    after_entered = threading.Event()
    after_cancelled = threading.Event()
    committed_vid_box: list[str] = []

    async def _after_commit_pause(kind: str, version_id: str) -> None:
        if kind == "expense_create_after_commit":
            committed_vid_box.append(version_id)
            after_entered.set()
            try:
                while True:
                    await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                after_cancelled.set()
                raise

    srv1 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=trip_db,
        op_timeout=0.35,
        shutdown_drain_timeout=0.4,
        after_commit_hook=_after_commit_pause,
    )
    info1 = srv1.start()
    try:
        host, port, pin = str(info1["lan_host"]), int(info1["lan_port"]), str(info1["cert_sha256"])
        hdr = _pair_device(srv1, info1, device_id=device_id, device_name="PostCommit Phone")
        grant = srv1.coordinator.bind_exchange_grant(
            paired_device_id=device_id,
            dataset_id=dataset_id,
            source_device_id=biz_id,
            travel_id=bj_tid,
            branch_id=bj_bid,
            can_write=True,
            can_lookup_receipt=True,
            can_read_expense_snapshot=True,
            can_read_itinerary_snapshot=False,
        )
        assert grant is not None
        gv = grant["grant_version"]

        post_raw = _expense_create_bytes(
            dataset_id=dataset_id,
            source_device_id=biz_id,
            operation_id="op-postcommit-ckpt-1",
            travel_id=bj_tid,
            branch_id=bj_bid,
            entity_id="exp-postcommit-ckpt-1",
            expected_revision_id=bj_head,
            title="已提交未更新检查点消费",
            amount_cents=7788,
        )
        st_to, bd_to = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=post_raw,
            headers={**hdr, "X-Exchange-Grant-Version": gv},
        )
        assert st_to == 504
        assert bd_to == {"ok": False, "error": "exchange_timeout"}
        assert after_entered.is_set()
        assert len(committed_vid_box) == 1
        committed_vid = committed_vid_box[0]

        rep1 = srv1.stop()
        assert after_cancelled.is_set()
        assert rep1["ok"] is True
        assert rep1["completed"] is True
        assert rep1["lock_held"] is False
        assert rep1["loop_closed"] is True
        assert rep1["stage_order"] == [
            "listeners_stopped",
            "tasks_drained",
            "loop_closed",
            "lock_released",
        ]
        ex1 = rep1["exchange"]
        assert ex1["cancelled_tasks"] == ["expense_create"]
        assert ex1["cancelled_after_commit"] == ["expense_create"]
        assert ex1["cancelled_rolled_back"] == []
        assert ex1["rolled_back_transactions"] == []
        assert any(
            o.get("kind") == "expense_create"
            and o.get("task_status") == "cancelled"
            and o.get("tx_status") == "committed"
            and o.get("outcome") == "cancelled_after_commit"
            and o.get("checkpoint_updated") is False
            and o.get("version_id") == committed_vid
            for o in ex1["outcomes"]
        )
    except BaseException:
        srv1.stop()
        raise

    # Confirm checkpoint_id is still NULL right after stop, and expense is committed ONCE.
    with closing(sqlite3.connect(trip_db)) as db:
        row = db.execute(
            "SELECT checkpoint_id FROM versions WHERE id = ?", (committed_vid,)
        ).fetchone()
    assert row is not None and row[0] is None
    head_post, exps_post = _branch_expenses(trip_db, bj_bid)
    assert head_post == committed_vid
    assert ("exp-postcommit-ckpt-1", 7788) in exps_post

    # Restart -> lookup recovers original receipt, replay succeeds idempotently (ledger ONCE).
    srv2 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=port, trip_db=trip_db)
    srv2.start()
    try:
        st_lk, bd_lk = pinned_https_request(
            srv2.bind_host,
            srv2.lan_port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=srv2.cert_sha256,
            raw_body=_receipt_lookup_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-postcommit-ckpt-1",
            ),
            headers={**hdr, "X-Exchange-Grant-Version": gv},
        )
        assert st_lk == 200
        assert bd_lk["state"] == "committed"
        assert bd_lk["receipt"]["result_revision_id"] == committed_vid

        st_rep, bd_rep = pinned_https_request(
            srv2.bind_host,
            srv2.lan_port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=srv2.cert_sha256,
            raw_body=post_raw,
            headers={**hdr, "X-Exchange-Grant-Version": gv},
        )
        assert st_rep == 200
        assert bd_rep["replayed"] is True
        assert bd_rep["state"] == "committed"
        assert bd_rep["receipt"]["result_revision_id"] == committed_vid

        with closing(sqlite3.connect(trip_db)) as db:
            row_after = db.execute(
                "SELECT checkpoint_id FROM versions WHERE id = ?", (committed_vid,)
            ).fetchone()
            head_plan = db.execute(
                "SELECT p.itinerary FROM versions v JOIN plans p ON p.version_id = v.id "
                "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                (bj_bid,),
            ).fetchone()
        assert row_after is not None and row_after[0] is not None
        assert head_plan is not None
        exps = json.loads(head_plan[0])["expenses"]
        assert sum(1 for e in exps if e["id"] == "exp-postcommit-ckpt-1") == 1
    finally:
        srv2.stop()

    # --- Part 2 Mode A: failed cleanup on stuck accepted grant mutation -> retry stop() ---
    mut_entered = threading.Event()
    mut_release = threading.Event()

    def _mut_hook(action: str, dev: str) -> None:
        if action == "bind_exchange" and dev == device_id:
            mut_entered.set()
            mut_release.wait(timeout=10.0)

    srv3 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=port,
        trip_db=trip_db,
        shutdown_drain_timeout=0.1,
        handler_wait_timeout=0.2,
        mutation_hook=_mut_hook,
    )
    srv3.start()
    try:
        bind_out: list[tuple[int, dict[str, Any]]] = []
        bind_err: list[BaseException] = []

        def _do_bind() -> None:
            try:
                bind_out.append(
                    _control_post(
                        state_dir,
                        "/control/devices/bind-exchange",
                        {
                            "device_id": device_id,
                            "dataset_id": dataset_id,
                            "source_device_id": biz_id,
                            "travel_id": bj_tid,
                            "branch_id": bj_bid,
                            "can_write": True,
                            "can_lookup_receipt": True,
                            "can_read_expense_snapshot": True,
                            "can_read_itinerary_snapshot": False,
                        },
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted empty
                bind_err.append(exc)

        bind_thread = threading.Thread(target=_do_bind)
        bind_thread.start()
        assert mut_entered.wait(timeout=5.0)

        # 1st stop() fails because accepted bind-exchange stays blocked past handler_wait_timeout.
        with pytest.raises(RuntimeError, match="did not finish"):
            srv3.stop()
        assert srv3.last_shutdown_report is not None
        assert srv3.last_shutdown_report["ok"] is False
        assert srv3.last_shutdown_report["completed"] is False
        assert srv3.last_shutdown_report["lock_held"] is True
        assert srv3.last_shutdown_report["loop_closed"] is False
        assert device_id in srv3.last_shutdown_report["active_devices"]
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        # 2nd stop() while STILL stuck MUST raise RuntimeError again (NEVER return {}!).
        with pytest.raises(RuntimeError, match="did not finish"):
            srv3.stop()
        assert srv3.last_shutdown_report["ok"] is False
        assert srv3.last_shutdown_report["completed"] is False
        assert srv3.last_shutdown_report["lock_held"] is True
        assert srv3.last_shutdown_report["loop_closed"] is False
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        # Unblock grant mutation -> 3rd stop() succeeds and releases lock!
        mut_release.set()
        bind_thread.join(timeout=5.0)
        assert bind_err == []
        assert len(bind_out) == 1 and bind_out[0][0] == 200
        gv_after_bind = bind_out[0][1]["grant"]["grant_version"]

        rep3 = srv3.stop()
        assert rep3["ok"] is True
        assert rep3["completed"] is True
        assert rep3["lock_held"] is False
        assert rep3["loop_closed"] is True
        assert rep3["stage_order"] == [
            "listeners_stopped",
            "tasks_drained",
            "loop_closed",
            "lock_released",
        ]
        # 4th stop() after real completion returns the exact completed report.
        assert srv3.stop() == rep3
    except BaseException:
        mut_release.set()
        with suppress(Exception):
            srv3.stop()
        raise

    # --- Part 2 Mode B: slow rollback exceeds cancel_wait_timeout -> retry stop() ---
    slow_entered = threading.Event()
    slow_allow_unwind = threading.Event()

    async def _slow_unwind_before_commit(kind: str) -> None:
        if kind == "expense_create":
            slow_entered.set()
            try:
                while True:
                    await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                while not slow_allow_unwind.is_set():
                    await asyncio.sleep(0.02)
                raise

    srv4 = ForegroundPairingServer(
        state_dir,
        bind_host="127.0.0.1",
        port=port,
        trip_db=trip_db,
        op_timeout=0.3,
        shutdown_drain_timeout=0.1,
        cancel_wait_timeout=0.15,
        handler_wait_timeout=0.2,
        before_commit_hook=_slow_unwind_before_commit,
    )
    srv4.start()
    try:
        st_to4, bd_to4 = pinned_https_request(
            srv4.bind_host,
            srv4.lan_port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=srv4.cert_sha256,
            raw_body=_expense_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-slow-rollback-retry-1",
                travel_id=bj_tid,
                branch_id=bj_bid,
                entity_id="exp-slow-rollback-retry-1",
                expected_revision_id=committed_vid,
                title="慢回滚重试停服测试",
                amount_cents=1357,
            ),
            headers={**hdr, "X-Exchange-Grant-Version": gv_after_bind},
        )
        assert st_to4 == 504
        assert bd_to4 == {"ok": False, "error": "exchange_timeout"}
        assert slow_entered.is_set()

        # 1st stop() fails because cancelled task hasn't finished unwinding/rolling back yet.
        with pytest.raises(RuntimeError, match="did not terminate"):
            srv4.stop()
        assert srv4.last_shutdown_report is not None
        assert srv4.last_shutdown_report["ok"] is False
        assert srv4.last_shutdown_report["completed"] is False
        assert srv4.last_shutdown_report["lock_held"] is True
        assert srv4.last_shutdown_report["loop_closed"] is False
        assert srv4.last_shutdown_report["exchange"]["inflight_remaining"] == 1
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        # 2nd stop() while STILL unwinding MUST fail again (real status, never {}).
        with pytest.raises(RuntimeError, match="did not terminate"):
            srv4.stop()
        assert srv4.last_shutdown_report["ok"] is False
        assert srv4.last_shutdown_report["completed"] is False
        assert srv4.last_shutdown_report["lock_held"] is True
        assert srv4.last_shutdown_report["loop_closed"] is False
        with pytest.raises(StateDirAlreadyLocked):
            ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)

        # Allow rollback to complete -> 3rd stop() succeeds cleanly and releases lock!
        slow_allow_unwind.set()
        rep4 = srv4.stop()
        assert rep4["ok"] is True
        assert rep4["completed"] is True
        assert rep4["lock_held"] is False
        assert rep4["loop_closed"] is True
        assert rep4["exchange"]["cancelled_tasks"] == ["expense_create"]
        assert rep4["exchange"]["cancelled_rolled_back"] == ["expense_create"]
        assert rep4["exchange"]["rolled_back_transactions"] == ["expense_create"]
        assert rep4["exchange"]["cancelled_after_commit"] == []
        assert "exp-slow-rollback-retry-1" not in {
            eid for eid, _ in _branch_expenses(trip_db, bj_bid)[1]
        }
    except BaseException:
        slow_allow_unwind.set()
        with suppress(Exception):
            srv4.stop()
        raise

    # New instance can now cleanly acquire server.lock on the same state_dir and port!
    srv5 = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=port, trip_db=trip_db)
    srv5.start()
    try:
        st_ok5, bd_ok5 = pinned_https_request(
            srv5.bind_host,
            srv5.lan_port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=srv5.cert_sha256,
            headers={**hdr, "X-Exchange-Scope-Version": EXCHANGE_SCOPE_CONTRACT_VERSION_V2},
        )
        assert st_ok5 == 200
        assert bd_ok5["scope"]["grant_version"] == gv_after_bind
    finally:
        srv5.stop()


@pytest.mark.asyncio
async def test_cancellation_during_commit_acknowledges_durable_write(tmp_path, monkeypatch):
    db_path = tmp_path / "commit.sqlite"
    committed = asyncio.Event()
    acknowledge = asyncio.Event()
    recorded = asyncio.Event()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("CREATE TABLE amounts(cents INTEGER)")
        await db.execute("INSERT INTO amounts VALUES (123)")
        commit = db.commit

        async def delayed_reply():
            await commit()
            committed.set()
            await acknowledge.wait()

        monkeypatch.setattr(db, "commit", delayed_reply)
        task = asyncio.create_task(_commit_exchange_transaction(db, recorded.set))
        await asyncio.wait_for(committed.wait(), timeout=5)
        task.cancel()
        acknowledge.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    with closing(sqlite3.connect(db_path)) as reader:
        assert reader.execute("SELECT cents FROM amounts").fetchall() == [(123,)]
    assert recorded.is_set()


def test_cli_retries_incomplete_shutdown_before_process_exit(tmp_path):
    # Inject one recoverable cleanup failure at the real CLI boundary.
    script = """from desktop import lan_pairing as lan
import sys
class Fixture(lan.ForegroundPairingServer):
    def start(self):
        info = super().start()
        self.stop_event.set()
        return info
    def stop(self):
        if self.last_shutdown_report is None:
            held = self._state_lock.is_held()
            self.last_shutdown_report = {"lock_held": held, "completed": False}
            raise RuntimeError("fixture cleanup pending")
        return super().stop()
lan.ForegroundPairingServer = Fixture
sys.exit(lan.main(["serve", "--state-dir", sys.argv[1]]))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
        check=True,
    )
    reports = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
    assert {"lock_held": True, "completed": False} in reports
    assert reports[-1]["completed"] is True
