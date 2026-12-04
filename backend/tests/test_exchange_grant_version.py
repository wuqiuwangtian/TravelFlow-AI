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

import hashlib
import http.client
import json
import secrets
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.exchange_outbox import _sort_utf16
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
        snap_results: list[tuple[int, dict[str, Any]]] = []
        pull_results: list[tuple[int, dict[str, Any]]] = []
        rebind_status: list[int] = []

        def _worker_snap() -> None:
            barrier.wait()
            snap_results.append(
                pinned_https_request(
                    host,
                    port,
                    "GET",
                    "/exchange/expense-snapshot",
                    expected_cert_sha256=pin,
                    headers=hdr_a,
                )
            )

        def _worker_pull() -> None:
            barrier.wait()
            pull_results.append(
                pinned_https_request(
                    host,
                    port,
                    "POST",
                    "/exchange/expense-patch/pull",
                    expected_cert_sha256=pin,
                    raw_body=b"{}",
                    headers=hdr_a,
                )
            )

        def _worker_rebind() -> None:
            barrier.wait()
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
            rebind_status.append(st)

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
    finally:
        srv.stop()
