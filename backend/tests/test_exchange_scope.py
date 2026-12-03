"""Regression tests for read-only GET /exchange/scope candidate (0.1.0-candidate.1).

Verifies:
1. All fixed normative vectors and canonical digests in contracts/exchange-scope-candidate/.
2. Paired HTTPS GET /exchange/scope on a two-trip, four-branch isolated database:
   - Unauthenticated (401), paired without grant (403), query-string override rejection (404).
   - Active grant returns dataset_id, travel_id/title, branch_id/title, paired/source IDs,
     strict boolean permissions, and deterministic scope_sha256.
   - Independent snapshot & itinerary permission toggles and live trip rename reflection.
   - Explicit re-binding to a second fictional trip updates GET /exchange/scope immediately.
   - Full server restart preserves identical scope and scope_sha256.
   - Target failures (archived trip -> 409, deleted branch -> 404, versionless branch -> 409)
     and revocation (403) fail closed with zero leakage of other trips.
3. Isolated handoff CLI `exchange-scope` entry and unrelated SQLite rejection.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from app.services.exchange_outbox import _sort_utf16
from app.services.exchange_scope import (
    EXCHANGE_SCOPE_CONTRACT_ID,
    EXCHANGE_SCOPE_CONTRACT_VERSION,
    compute_scope_sha256,
    read_authorized_exchange_scope,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop.lan_pairing import (  # noqa: E402
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)

CONTRACT_DIR = REPO_ROOT / "contracts" / "exchange-scope-candidate"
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
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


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


async def test_contract_normative_vectors_and_canonical_digests(tmp_path: Path) -> None:
    """Every normative vector and canonical digest in exchange-scope-candidate matches code."""
    digests = json.loads((CONTRACT_DIR / "canonical-digests.json").read_text(encoding="utf-8"))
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
        computed[item["id"]] = sha

    for rel in digests["relations"]:
        vals = {computed[cid] for cid in rel["ids"]}
        if rel["relation"] == "same":
            assert len(vals) == 1
        else:
            assert len(vals) == len(rel["ids"])

    normative = json.loads((CONTRACT_DIR / "normative-vectors.json").read_text(encoding="utf-8"))
    assert normative["contract_id"] == EXCHANGE_SCOPE_CONTRACT_ID
    assert normative["contract_version"] == EXCHANGE_SCOPE_CONTRACT_VERSION

    for idx, sc in enumerate(normative["scenarios"]):
        sc_dir = tmp_path / f"vec_{idx}_{sc['id']}"
        trip_dir = sc_dir / "trip"
        state_dir = sc_dir / "state"
        _init_two_trip_isolated_db(trip_dir)
        trip_db = trip_dir / "travel.sqlite"

        inp = sc["input"]
        db_state = inp["db_state"]
        grant_in = inp.get("grant")
        if db_state == "granted_branch_deleted":
            assert grant_in is not None
            with closing(sqlite3.connect(trip_db)) as db:
                db.execute(
                    "DELETE FROM plans WHERE version_id IN "
                    "(SELECT id FROM versions WHERE branch_id = ?)",
                    (grant_in["branch_id"],),
                )
                db.execute("DELETE FROM versions WHERE branch_id = ?", (grant_in["branch_id"],))
                db.execute("DELETE FROM branches WHERE id = ?", (grant_in["branch_id"],))
                db.commit()
        elif db_state == "granted_trip_archived":
            assert grant_in is not None
            with closing(sqlite3.connect(trip_db)) as db:
                db.execute(
                    "UPDATE sessions SET archived = 1 WHERE id = ?", (grant_in["travel_id"],)
                )
                db.commit()
        elif db_state == "granted_branch_without_head":
            assert grant_in is not None
            with closing(sqlite3.connect(trip_db)) as db:
                db.execute(
                    "DELETE FROM plans WHERE version_id IN "
                    "(SELECT id FROM versions WHERE branch_id = ?)",
                    (grant_in["branch_id"],),
                )
                db.execute("DELETE FROM versions WHERE branch_id = ?", (grant_in["branch_id"],))
                db.commit()

        srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
        try:
            info = srv.start()
            host = str(info["lan_host"])
            port = int(info["lan_port"])
            pin = str(info["cert_sha256"])

            auth_state = inp["auth_state"]
            if auth_state == "unauthenticated":
                headers: dict[str, str] = {}
            elif auth_state == "paired_without_grant":
                headers = _pair_device(
                    srv, info, device_id="android-paired-unauth", device_name="Unauth Phone"
                )
            elif auth_state == "revoked":
                headers = _pair_device(
                    srv, info, device_id="android-paired-revoked", device_name="Revoked Phone"
                )
                srv.coordinator.revoke_device("android-paired-revoked")
            elif auth_state == "active_grant":
                assert grant_in is not None
                headers = _pair_device(
                    srv,
                    info,
                    device_id=grant_in["paired_device_id"],
                    device_name=f"Vec Phone {sc['id']}",
                )
                perms = grant_in["permissions"]
                ok = srv.store.bind_exchange_grant(
                    paired_device_id=grant_in["paired_device_id"],
                    dataset_id=grant_in["dataset_id"],
                    source_device_id=grant_in["source_device_id"],
                    travel_id=grant_in["travel_id"],
                    branch_id=grant_in["branch_id"],
                    can_write=perms["can_write"],
                    can_lookup_receipt=perms["can_lookup_receipt"],
                    can_read_expense_snapshot=perms["can_read_expense_snapshot"],
                    can_read_itinerary_snapshot=perms["can_read_itinerary_snapshot"],
                )
                assert ok is not None
            else:
                raise AssertionError(f"Unexpected auth_state: {auth_state}")

            status, body = pinned_https_request(
                host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=headers
            )
            assert status == sc["expected"]["http_status"], sc["id"]
            assert body == sc["expected"]["response"], sc["id"]
        finally:
            srv.stop()

    # Also verify service-level direct call rejects empty/non-bool parameters fail-closed.
    trip_dir = tmp_path / "direct_trip"
    init_res = _init_two_trip_isolated_db(trip_dir)
    bad_res = await read_authorized_exchange_scope(
        trip_dir / "travel.sqlite",
        paired_device_id="dev-1",
        source_device_id="biz-1",
        dataset_id=init_res["dataset_id"],
        travel_id=init_res["travel_id"],
        branch_id=init_res["branch_id"],
        can_write=1,  # type: ignore[arg-type]
        can_lookup_receipt=True,
        can_read_expense_snapshot=False,
        can_read_itinerary_snapshot=False,
    )
    assert bad_res == {"ok": False, "error": "target_unavailable"}


def test_paired_https_exchange_scope_two_trips_rebind_permissions_target_failures_and_restart(
    tmp_path: Path,
) -> None:
    """End-to-end HTTPS GET /exchange/scope across 2 trips, rebind, toggles, failures & restart."""
    trip_dir = tmp_path / "trip"
    state_dir = tmp_path / "pairing-state"
    init_res = _init_two_trip_isolated_db(trip_dir)
    trip_db = trip_dir / "travel.sqlite"

    dataset_id = init_res["dataset_id"]
    bj_tid = init_res["travel_id"]
    bj_bid = init_res["branch_id"]
    hz = init_res["second_trip"]
    hz_tid = hz["travel_id"]
    hz_main_bid = hz["main_branch_id"]
    hz_fork_bid = hz["fork_branch_id"]

    # First check exchange_not_enabled (503) when started without --trip-db.
    srv_no_db = ForegroundPairingServer(tmp_path / "state-no-db", bind_host="127.0.0.1", port=0)
    try:
        info_no_db = srv_no_db.start()
        hdr_no_db = _pair_device(
            srv_no_db, info_no_db, device_id="paired-no-db", device_name="No DB Phone"
        )
        st_503, body_503 = pinned_https_request(
            info_no_db["lan_host"],
            info_no_db["lan_port"],
            "GET",
            "/exchange/scope",
            expected_cert_sha256=info_no_db["cert_sha256"],
            headers=hdr_no_db,
        )
        assert st_503 == 503
        assert body_503 == {"ok": False, "error": "exchange_not_enabled"}
    finally:
        srv_no_db.stop()

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    host = str(info["lan_host"])
    port = int(info["lan_port"])
    pin = str(info["cert_sha256"])
    try:
        # 1. Unauthenticated caller -> 401 unauthorized, zero trip info leaked.
        st_401, body_401 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin
        )
        assert st_401 == 401
        assert body_401 == {"ok": False, "error": "unauthorized"}

        # 2. Paired Device A & Device B before authorization -> 403 exchange_not_authorized.
        hdr_a = _pair_device(srv, info, device_id="paired-scope-a", device_name="Scope Phone A")
        hdr_b = _pair_device(srv, info, device_id="paired-scope-b", device_name="Scope Phone B")
        st_unauth, body_unauth = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_unauth == 403
        assert body_unauth == {"ok": False, "error": "exchange_not_authorized"}
        assert "北京三日游" not in json.dumps(body_unauth, ensure_ascii=False)
        assert "杭州两日游" not in json.dumps(body_unauth, ensure_ascii=False)

        # 3. Authorize Device A on 北京三日游 / 主方案 (default snapshot/itinerary OFF).
        assert srv.store.bind_exchange_grant(
            paired_device_id="paired-scope-a",
            dataset_id=dataset_id,
            source_device_id="biz-scope-a",
            travel_id=bj_tid,
            branch_id=bj_bid,
            can_write=True,
            can_lookup_receipt=True,
            can_read_expense_snapshot=False,
            can_read_itinerary_snapshot=False,
        )
        # Query-string override MUST be rejected (404 not_found).
        st_qs, body_qs = pinned_https_request(
            host,
            port,
            "GET",
            f"/exchange/scope?travel_id={hz_tid}&branch_id={hz_main_bid}",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_qs == 404
        assert body_qs == {"ok": False, "error": "not_found"}

        st_a1, body_a1 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_a1 == 200
        assert body_a1["access_mode"] == "read_only"
        assert body_a1["scope"]["paired_device_id"] == "paired-scope-a"
        assert body_a1["scope"]["source_device_id"] == "biz-scope-a"
        assert body_a1["scope"]["dataset_id"] == dataset_id
        assert body_a1["scope"]["travel_id"] == bj_tid
        assert body_a1["scope"]["travel_title"] == "北京三日游"
        assert body_a1["scope"]["branch_id"] == bj_bid
        assert body_a1["scope"]["branch_title"] == "主方案"
        assert body_a1["scope"]["permissions"] == {
            "can_write": True,
            "can_lookup_receipt": True,
            "can_read_expense_snapshot": False,
            "can_read_itinerary_snapshot": False,
        }

        # 4. Toggle expense snapshot & itinerary snapshot permissions independently.
        assert srv.store.set_snapshot_read_permission("paired-scope-a", allow=True)
        st_a2, body_a2 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_a2 == 200
        assert body_a2["scope"]["permissions"]["can_read_expense_snapshot"] is True
        assert body_a2["scope"]["permissions"]["can_read_itinerary_snapshot"] is False
        assert body_a2["scope"]["scope_sha256"] != body_a1["scope"]["scope_sha256"]

        assert srv.store.set_itinerary_snapshot_permission("paired-scope-a", allow=True)
        st_a3, body_a3 = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_a3 == 200
        assert body_a3["scope"]["permissions"]["can_read_itinerary_snapshot"] is True

        # 5. Live trip rename is reflected in travel_title.
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute("UPDATE sessions SET title = ? WHERE id = ?", ("北京秋日三日游", bj_tid))
            db.commit()
        st_ren, body_ren = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_ren == 200
        assert body_ren["scope"]["travel_title"] == "北京秋日三日游"

        # 6. Explicitly re-bind Device A to 杭州两日游 / 西湖主方案; bind Device B to 西溪备选.
        assert srv.store.bind_exchange_grant(
            paired_device_id="paired-scope-a",
            dataset_id=dataset_id,
            source_device_id="biz-scope-a",
            travel_id=hz_tid,
            branch_id=hz_main_bid,
            can_write=True,
            can_lookup_receipt=True,
            can_read_expense_snapshot=True,
            can_read_itinerary_snapshot=False,
        )
        assert srv.store.bind_exchange_grant(
            paired_device_id="paired-scope-b",
            dataset_id=dataset_id,
            source_device_id="biz-scope-b",
            travel_id=hz_tid,
            branch_id=hz_fork_bid,
            can_write=True,
            can_lookup_receipt=True,
            can_read_expense_snapshot=False,
            can_read_itinerary_snapshot=True,
        )
        st_rebind, body_rebind = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_rebind == 200
        assert body_rebind["scope"]["travel_id"] == hz_tid
        assert body_rebind["scope"]["travel_title"] == "杭州两日游"
        assert body_rebind["scope"]["branch_id"] == hz_main_bid
        assert body_rebind["scope"]["branch_title"] == "西湖主方案"
        assert body_rebind["scope"]["permissions"]["can_read_itinerary_snapshot"] is False
        sha_before_restart = body_rebind["scope"]["scope_sha256"]
    finally:
        srv.stop()

    # 7. Service restart on exact same state_dir, port, cert & trip_db preserves scope identically.
    srv2 = ForegroundPairingServer(state_dir, bind_host=host, port=port, trip_db=trip_db)
    info2 = srv2.start()
    try:
        assert info2["cert_sha256"] == pin
        assert info2["lan_port"] == port
        st_after, body_after = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_after == 200
        assert body_after["scope"]["scope_sha256"] == sha_before_restart
        assert body_after["scope"]["travel_title"] == "杭州两日游"
        assert body_after["scope"]["branch_title"] == "西湖主方案"

        # A newer committed revision without a plan must not inherit the old plan.
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute(
                "INSERT INTO versions(id, branch_id, seq, created_at) "
                "SELECT 'scope-missing-head-plan', branch_id, MAX(seq) + 1, CURRENT_TIMESTAMP "
                "FROM versions WHERE branch_id = ? GROUP BY branch_id",
                (hz_fork_bid,),
            )
            db.commit()
        status, body = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_b
        )
        assert (status, body) == (409, {"ok": False, "error": "target_unavailable"})

        # 8. Delete Device B's granted branch -> 404 target_not_found, zero other-trip leakage.
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute(
                "DELETE FROM plans WHERE version_id IN "
                "(SELECT id FROM versions WHERE branch_id = ?)",
                (hz_fork_bid,),
            )
            db.execute("DELETE FROM versions WHERE branch_id = ?", (hz_fork_bid,))
            db.execute("DELETE FROM branches WHERE id = ?", (hz_fork_bid,))
            db.commit()
        st_b_del, body_b_del = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_b
        )
        assert st_b_del == 404
        assert body_b_del == {"ok": False, "error": "target_not_found"}
        assert "scope" not in body_b_del

        # 9. Archive 杭州两日游 -> Device A gets 409 target_unavailable, zero 北京 leakage!
        with closing(sqlite3.connect(trip_db)) as db:
            db.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (hz_tid,))
            db.commit()
        st_a_arch, body_a_arch = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_a_arch == 409
        assert body_a_arch == {"ok": False, "error": "target_unavailable"}
        assert "scope" not in body_a_arch
        assert "北京" not in json.dumps(body_a_arch, ensure_ascii=False)

        # 10. Revoke Device A -> 403 device_revoked with zero trip leakage.
        assert srv2.coordinator.revoke_device("paired-scope-a")
        st_a_rev, body_a_rev = pinned_https_request(
            host, port, "GET", "/exchange/scope", expected_cert_sha256=pin, headers=hdr_a
        )
        assert st_a_rev == 403
        assert body_a_rev == {"ok": False, "error": "device_revoked"}
        assert "scope" not in body_a_rev
    finally:
        srv2.stop()


def test_handoff_cli_exchange_scope_and_unrelated_db(tmp_path: Path) -> None:
    """Isolated CLI exchange-scope entry works on handoff DB and rejects unrelated SQLite."""
    trip_dir = tmp_path / "cli-trip"
    init_res = _init_two_trip_isolated_db(trip_dir)
    # A read-only inspection must not run schema setup on an existing isolated copy.
    trip_db = trip_dir / "travel.sqlite"
    with closing(sqlite3.connect(trip_db)) as db:
        db.execute("DROP INDEX idx_sessions_updated")
        db.commit()
    before_scope_read = trip_db.read_bytes()
    proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "exchange-scope",
            "--database",
            str(trip_dir / "travel.sqlite"),
            "--scope",
            str(trip_dir / "scope.json"),
            "--travel-id",
            init_res["travel_id"],
            "--branch-id",
            init_res["branch_id"],
            "--source-device-id",
            init_res["authorized_devices"][0],
            "--paired-device-id",
            "cli-paired-1",
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    assert trip_db.read_bytes() == before_scope_read
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["access_mode"] == "read_only"
    assert out["scope"]["travel_title"] == "北京三日游"
    assert out["scope"]["branch_title"] == "主方案"
    assert out["scope"]["permissions"] == {
        "can_write": True,
        "can_lookup_receipt": True,
        "can_read_expense_snapshot": False,
        "can_read_itinerary_snapshot": False,
    }

    # Unrelated SQLite database MUST be rejected without modification.
    unrelated = tmp_path / "unrelated.sqlite"
    with closing(sqlite3.connect(unrelated)) as db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        db.execute("INSERT INTO notes (body) VALUES ('keep-untouched')")
        db.commit()
    before_bytes = unrelated.read_bytes()
    bad_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_SCRIPT),
            "exchange-scope",
            "--database",
            str(unrelated),
            "--scope",
            str(trip_dir / "scope.json"),
            "--travel-id",
            init_res["travel_id"],
            "--branch-id",
            init_res["branch_id"],
            "--source-device-id",
            init_res["authorized_devices"][0],
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert bad_proc.returncode != 0
    assert unrelated.read_bytes() == before_bytes
