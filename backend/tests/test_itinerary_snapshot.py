"""Verification suite for travelflow.itinerary-day-snapshot-candidate 0.1.0-candidate.1.

Covers:
1. All normative vectors & canonical digests in contracts/itinerary-day-snapshot-candidate/.
2. Single-transaction WAL consistent read when a concurrent itinerary edit commits mid-read.
3. Corrupted itinerary/requirements JSON, invalid departure_date, and unsafe revision_seq
   fail-closed behavior (invalid_target_state).
4. Full paired HTTPS GET /exchange/itinerary-snapshot authorization:
   - unauthenticated -> 401
   - paired without trip grant -> 403 exchange_not_authorized
   - expense-only permissions (can_write + can_lookup_receipt + can_read_expense_snapshot)
     WITHOUT can_read_itinerary_snapshot -> 403 unauthorized
   - itinerary-only grant (can_read_itinerary_snapshot=True, all expense flags False) ->
     200 on itinerary snapshot, 403 on expense snapshot & receipt lookup
   - query-string branch override -> 404
   - empty day, missing start_time kept null, exact day/activity order, cross-branch isolation
   - independent itinerary revoke -> 403 unauthorized while expense snapshot stays 200
   - full device revoke -> 403 device_revoked with zero snapshot payload
5. Legacy pairing.sqlite migration (with can_read_expense_snapshot=1 but no itinerary column)
   defaults can_read_itinerary_snapshot=0 both offline and online.
6. Isolated CLI repro entry (exchange_trip_handoff.py itinerary-snapshot).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
CONTRACT_DIR = REPO_ROOT / "contracts" / "itinerary-day-snapshot-candidate"
HANDOFF_CLI = BACKEND_ROOT / "scripts" / "exchange_trip_handoff.py"

for p in (str(REPO_ROOT), str(BACKEND_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from desktop.lan_pairing import (  # noqa: E402
    ForegroundPairingServer,
    _control_call,
    compute_sas_code,
    pinned_https_request,
)
from desktop.lan_sync import _read_persisted_pairing_db  # noqa: E402

from app.domain.itinerary import DayPlan, Itinerary, ScheduledActivity  # noqa: E402
from app.domain.models import Requirements  # noqa: E402
from app.services.itinerary_snapshot import (  # noqa: E402
    MAX_SAFE_INTEGER,
    MIN_SAFE_INTEGER,
    read_authorized_itinerary_snapshot,
)
from app.storage.database import create_connection  # noqa: E402
from app.storage.session_store import SessionStore  # noqa: E402


def _init_handoff_trip(
    work_dir: Path,
    *,
    allow_expense_snapshot: bool = False,
    allow_itinerary_snapshot: bool = False,
) -> dict:
    cmd = [sys.executable, str(HANDOFF_CLI), "init-trip", "--work-dir", str(work_dir)]
    if allow_expense_snapshot:
        cmd.append("--allow-expense-snapshot")
    if allow_itinerary_snapshot:
        cmd.append("--allow-itinerary-snapshot")
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    return json.loads(proc.stdout.decode("utf-8"))


def _pair_device(
    state_dir: Path, host: str, port: int, pin: str, *, paired_device_id: str
) -> dict[str, str]:
    st_open, sess = _control_call(state_dir, "POST", "/control/pairing/open", {"ttl_seconds": 120})
    assert st_open == 200
    nonce = secrets.token_hex(16)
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
            "device_name": f"Itinerary Test {paired_device_id}",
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
    st_app, _ = _control_call(
        state_dir,
        "POST",
        "/control/pairing/approve",
        {"request_id": req["request_id"], "sas_code": sas},
    )
    assert st_app == 200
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
    return {"Authorization": f"Bearer {done['device_token']}", "X-Device-Id": paired_device_id}


@pytest.mark.asyncio
async def test_contract_normative_vectors_and_canonical_digests(tmp_path: Path):
    """Execute every scenario in contracts/itinerary-day-snapshot-candidate/normative-vectors."""
    normative = json.loads((CONTRACT_DIR / "normative-vectors.json").read_text(encoding="utf-8"))
    digests_doc = json.loads((CONTRACT_DIR / "canonical-digests.json").read_text(encoding="utf-8"))
    digest_by_id = {c["id"]: c["sha256"] for c in digests_doc["cases"]}

    for sc in normative["scenarios"]:
        inp = sc["input"]
        db_path = tmp_path / f"{sc['id']}.sqlite"
        conn = await create_connection(db_path)
        try:
            await conn.execute(
                "INSERT INTO sessions(id, title, created_at, updated_at, archived) "
                "VALUES (?, ?, '2026-11-21T14:00:00', '2026-11-21T14:12:00', 0)",
                (inp["travel_id"], inp["travel_title"]),
            )
            await conn.execute(
                "INSERT INTO branches(id, session_id, title, parent_branch_id, fork_version_id, "
                "is_primary, created_at) VALUES (?, ?, ?, NULL, NULL, 1, '2026-11-21T14:00:00')",
                (inp["branch_id"], inp["travel_id"], inp["branch_title"]),
            )
            for v in inp["versions"]:
                await conn.execute(
                    "INSERT INTO versions(id, branch_id, seq, summary, detail_level, trigger, "
                    "checkpoint_id, created_at) VALUES (?, ?, ?, 'fixture', 'L2_standard', "
                    "'itinerary_edit', NULL, '2026-11-21T14:12:00')",
                    (v["id"], inp["branch_id"], v["seq"]),
                )
                await conn.execute(
                    "INSERT INTO plans(version_id, markdown, citations, todos, searched_at, "
                    "itinerary, requirements) VALUES (?, '# fixture', '[]', '[]', NULL, ?, ?)",
                    (
                        v["id"],
                        json.dumps(v["itinerary"], ensure_ascii=False)
                        if v["itinerary"] is not None
                        else None,
                        json.dumps(v["requirements"], ensure_ascii=False)
                        if v["requirements"] is not None
                        else None,
                    ),
                )
            await conn.commit()

            actual = await read_authorized_itinerary_snapshot(
                SessionStore(conn),
                dataset_id=inp["dataset_id"],
                travel_id=inp["travel_id"],
                branch_id=inp["branch_id"],
            )
            assert actual == sc["expected"]["response"], f"Mismatch on scenario {sc['id']}"
            if actual["ok"] is True:
                assert actual["access_mode"] == "read_only"
                snap = actual["snapshot"]
                assert MIN_SAFE_INTEGER <= snap["revision_seq"] <= MAX_SAFE_INTEGER
                for d in snap["days"]:
                    for act in d["activities"]:
                        assert act["mobile_editable"] is False
                digest_key = f"itin-{sc['id'].lower()}"
                if digest_key in digest_by_id:
                    assert snap["snapshot_sha256"] == digest_by_id[digest_key]
            else:
                assert "snapshot" not in actual
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_consistent_read_isolates_concurrent_itinerary_edit_mid_snapshot(tmp_path: Path):
    """Concurrent itinerary revision committed mid-read MUST NOT tear snapshot version or days."""
    ctx = _init_handoff_trip(tmp_path / "trip-itin-concurrent")
    db_path = Path(ctx["database"])
    conn_read = await create_connection(db_path)
    conn_write = await create_connection(db_path)
    try:
        store_read = SessionStore(conn_read)
        store_write = SessionStore(conn_write)
        new_rev_ids: list[str] = []

        async def _commit_concurrent_itinerary_edit(head_rev: str) -> None:
            assert head_rev == ctx["current_revision_id"]
            detail = await store_write.get_version_detail(head_rev)
            assert detail is not None and detail.itinerary is not None
            updated_days = list(detail.itinerary.days)
            # Mutate Day 1 first activity (clear start_time to null, rename) AND add empty Day 4.
            first_day = updated_days[0].model_copy(deep=True)
            first_day.activities[0].title = "并发修改后的午门游览"
            first_day.activities[0].start_time = None
            first_day.activities[0].duration_minutes = None
            updated_days[0] = first_day
            updated_days.append(DayPlan(day=4, title="新增空天", activities=[]))
            updated_it = detail.itinerary.model_copy(update={"days": updated_days})
            updated_req = (detail.requirements or Requirements()).model_copy(
                update={"departure_date": date(2026, 12, 15)}
            )
            new_ver = await store_write.create_version(
                ctx["branch_id"],
                summary="并发修改行程并新增空天",
                detail_level=detail.version.detail_level,
                trigger="itinerary_edit",
            )
            await store_write.save_plan(
                new_ver.id,
                markdown="# updated",
                citations=[],
                todos=[],
                itinerary=updated_it,
                requirements=updated_req,
            )
            new_rev_ids.append(new_ver.id)

        snap_during = await read_authorized_itinerary_snapshot(
            store_read,
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
            on_after_head_read=_commit_concurrent_itinerary_edit,
        )
        assert len(new_rev_ids) == 1
        assert snap_during["ok"] is True
        s1 = snap_during["snapshot"]
        # In-flight read MUST see ONLY pre-edit revision, 3 days, original title/time, null date.
        assert s1["revision_id"] == ctx["current_revision_id"]
        assert s1["revision_seq"] == 3
        assert s1["departure_date"] is None
        assert [d["day"] for d in s1["days"]] == [1, 2, 3]
        assert s1["days"][0]["activities"][0]["title"] == "景点 1 A"
        assert s1["days"][0]["activities"][0]["start_time"] == "09:00"
        assert s1["summary"]["empty_day_count"] == 0

        # Subsequent read sees the newly committed revision consistently (4 days incl. empty Day 4).
        snap_after = await read_authorized_itinerary_snapshot(
            store_read,
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
        )
        assert snap_after["ok"] is True
        s2 = snap_after["snapshot"]
        assert s2["revision_id"] == new_rev_ids[0]
        assert s2["revision_seq"] == 4
        assert s2["departure_date"] == "2026-12-15"
        assert [(d["day"], d["date"], d["activity_count"]) for d in s2["days"]] == [
            (1, "2026-12-15", 2),
            (2, "2026-12-16", 2),
            (3, "2026-12-17", 2),
            (4, "2026-12-18", 0),
        ]
        assert s2["days"][0]["activities"][0]["title"] == "并发修改后的午门游览"
        assert s2["days"][0]["activities"][0]["start_time"] is None
        assert s2["days"][0]["activities"][0]["duration_minutes"] is None
        assert s2["summary"]["empty_day_count"] == 1
        assert s2["summary"]["missing_time_activity_count"] == 1
    finally:
        await conn_write.close()
        await conn_read.close()


@pytest.mark.asyncio
async def test_corrupted_json_invalid_date_and_unsafe_seq_fail_closed(tmp_path: Path):
    """Duplicate JSON keys, invalid departure_date, and unsafe seq fail closed."""
    cases = [
        (
            "dup-itinerary",
            '{"days":[],"days":[]}',
            "{}",
            1,
        ),
        (
            "dup-requirements",
            '{"days":[]}',
            '{"departure_date":null,"departure_date":null}',
            1,
        ),
        (
            "bad-date",
            '{"days":[]}',
            '{"departure_date":"2026-02-30"}',
            1,
        ),
        (
            "day-date-overflow",
            '{"days":[{"day":2,"activities":[]}]}',
            '{"departure_date":"9999-12-31"}',
            1,
        ),
        (
            "unsafe-seq",
            '{"days":[]}',
            "{}",
            MAX_SAFE_INTEGER + 1,
        ),
    ]
    for name, raw_it, raw_req, seq in cases:
        db_path = tmp_path / f"{name}.sqlite"
        conn = await create_connection(db_path)
        try:
            await conn.execute(
                "INSERT INTO sessions(id, title, created_at, updated_at, archived) "
                "VALUES ('t1', '测试', '2026-11-21T14:00:00', '2026-11-21T14:12:00', 0)"
            )
            await conn.execute(
                "INSERT INTO branches(id, session_id, title, parent_branch_id, fork_version_id, "
                "is_primary, created_at) VALUES ('b1', 't1', '主方案', NULL, NULL, 1, "
                "'2026-11-21T14:00:00')"
            )
            await conn.execute(
                "INSERT INTO versions(id, branch_id, seq, summary, detail_level, trigger, "
                "checkpoint_id, created_at) VALUES ('v1', 'b1', ?, 'fixture', 'L2_standard', "
                "'itinerary_edit', NULL, '2026-11-21T14:12:00')",
                (seq,),
            )
            await conn.execute(
                "INSERT INTO plans(version_id, markdown, citations, todos, searched_at, "
                "itinerary, requirements) VALUES ('v1', '# f', '[]', '[]', NULL, ?, ?)",
                (raw_it, raw_req),
            )
            await conn.commit()
            res = await read_authorized_itinerary_snapshot(
                SessionStore(conn),
                dataset_id="ds-test",
                travel_id="t1",
                branch_id="b1",
            )
            assert res == {"ok": False, "error": "invalid_target_state"}, name
        finally:
            await conn.close()


def test_paired_https_itinerary_snapshot_auth_branch_isolation_empty_day_and_revoke(
    tmp_path: Path,
):
    """End-to-end paired HTTPS verification for GET /exchange/itinerary-snapshot."""
    ctx = _init_handoff_trip(tmp_path / "trip-https-itin")
    trip_db = Path(ctx["database"])

    # Modify ONLY the fork branch in-place with an empty Day 2 + unique activity + untimed item
    # so cross-branch isolation and empty-day preservation are provably distinct between branches!
    import asyncio

    async def _seed_distinct_fork_itinerary() -> str:
        conn = await create_connection(trip_db)
        try:
            store = SessionStore(conn)
            fork_it = Itinerary(
                days=[
                    DayPlan(
                        day=1,
                        title="备选分支第一天",
                        activities=[
                            ScheduledActivity(
                                id="fork-act-untimed",
                                title="备选分支无时间活动",
                                kind="free_time",
                                start_time=None,
                                duration_minutes=None,
                                place_name="什刹海",
                                city="北京",
                            ),
                            ScheduledActivity(
                                id="fork-act-timed",
                                title="备选分支晚餐",
                                kind="meal",
                                start_time="18:30",
                                duration_minutes=90,
                                place_name="簋街",
                                city="北京",
                            ),
                        ],
                    ),
                    DayPlan(day=2, title="备选分支空天", activities=[]),
                ]
            )
            ver = await store.create_version(
                ctx["fork_branch_id"],
                summary="备选分支专属行程",
                detail_level="L2_standard",
                trigger="itinerary_edit",
            )
            await store.save_plan(
                ver.id,
                markdown="# fork",
                citations=[],
                todos=[],
                itinerary=fork_it,
                requirements=Requirements(departure_date=date(2026, 12, 20)),
            )
            return ver.id
        finally:
            await conn.close()

    fork_rev_2 = asyncio.run(_seed_distinct_fork_itinerary())
    state_dir = tmp_path / "pairing-itin"
    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]

        # 1. Unauthenticated -> 401 unauthorized.
        st_noauth, res_noauth = pinned_https_request(
            host, port, "GET", "/exchange/itinerary-snapshot", expected_cert_sha256=pin
        )
        assert st_noauth == 401 and res_noauth == {"ok": False, "error": "unauthorized"}

        hdr_exp_only = _pair_device(state_dir, host, port, pin, paired_device_id="paired-exp-only")
        hdr_itin_only = _pair_device(
            state_dir, host, port, pin, paired_device_id="paired-itin-only"
        )
        hdr_fork = _pair_device(state_dir, host, port, pin, paired_device_id="paired-itin-fork")

        # 2. Paired but NOT authorized for trip -> 403 exchange_not_authorized.
        st_unb, res_unb = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_unb == 403 and res_unb == {"ok": False, "error": "exchange_not_authorized"}

        # 3. Bind Device ExpOnly with ALL expense permissions (write + lookup + expense snapshot),
        #    OMITTING can_read_itinerary_snapshot -> MUST default to 0 and reject itinerary read!
        st_b1, res_b1 = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-exp-only",
                "dataset_id": ctx["dataset_id"],
                "source_device_id": "biz-exp-only",
                "travel_id": ctx["travel_id"],
                "branch_id": ctx["branch_id"],
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
            },
        )
        assert st_b1 == 200 and res_b1["grant"]["can_read_itinerary_snapshot"] == 0

        # Expense snapshot succeeds (200), but itinerary snapshot MUST fail (403 unauthorized)!
        st_exp_ok, res_exp_ok = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_exp_ok == 200 and res_exp_ok["ok"] is True

        st_itin_denied, res_itin_denied = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_itin_denied == 403 and res_itin_denied == {"ok": False, "error": "unauthorized"}
        assert "snapshot" not in res_itin_denied

        # 4. Bind Device ItinOnly with ONLY itinerary read (all expense flags False).
        st_b2, _ = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-itin-only",
                "dataset_id": ctx["dataset_id"],
                "source_device_id": "biz-itin-only",
                "travel_id": ctx["travel_id"],
                "branch_id": ctx["branch_id"],
                "can_write": False,
                "can_lookup_receipt": False,
                "can_read_expense_snapshot": False,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_b2 == 200

        # ItinOnly CANNOT read expense snapshot (403) but CAN read primary itinerary (200)!
        st_io_exp, res_io_exp = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_itin_only,
        )
        assert st_io_exp == 403 and res_io_exp == {"ok": False, "error": "unauthorized"}

        # Query-string branch override MUST be rejected with 404.
        st_qs, _ = pinned_https_request(
            host,
            port,
            "GET",
            f"/exchange/itinerary-snapshot?branch_id={ctx['fork_branch_id']}",
            expected_cert_sha256=pin,
            headers=hdr_itin_only,
        )
        assert st_qs == 404

        st_p, res_p = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_itin_only,
        )
        assert st_p == 200 and res_p["ok"] is True and res_p["access_mode"] == "read_only"
        sp = res_p["snapshot"]
        assert sp["branch_id"] == ctx["branch_id"]
        assert sp["revision_id"] == ctx["current_revision_id"]
        assert sp["departure_date"] is None
        assert [d["day"] for d in sp["days"]] == [1, 2, 3]
        assert "备选分支" not in json.dumps(sp, ensure_ascii=False)

        # 5. Bind Device Fork to fork branch -> sees ONLY fork itinerary (empty Day 2 + untimed).
        st_b3, _ = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-itin-fork",
                "dataset_id": ctx["dataset_id"],
                "source_device_id": "biz-itin-fork",
                "travel_id": ctx["travel_id"],
                "branch_id": ctx["fork_branch_id"],
                "can_write": False,
                "can_lookup_receipt": False,
                "can_read_expense_snapshot": False,
                "can_read_itinerary_snapshot": True,
            },
        )
        assert st_b3 == 200
        st_f, res_f = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_fork,
        )
        assert st_f == 200 and res_f["ok"] is True
        sf = res_f["snapshot"]
        assert sf["branch_id"] == ctx["fork_branch_id"]
        assert sf["revision_id"] == fork_rev_2
        assert sf["departure_date"] == "2026-12-20"
        assert [(d["day"], d["date"], d["activity_count"]) for d in sf["days"]] == [
            (1, "2026-12-20", 2),
            (2, "2026-12-21", 0),
        ]
        assert [a["id"] for a in sf["days"][0]["activities"]] == [
            "fork-act-untimed",
            "fork-act-timed",
        ]
        assert sf["days"][0]["activities"][0]["start_time"] is None
        assert sf["days"][0]["activities"][0]["duration_minutes"] is None
        assert sf["days"][0]["activities"][1]["start_time"] == "18:30"
        assert sf["summary"]["empty_day_count"] == 1
        assert sf["summary"]["missing_time_activity_count"] == 1
        assert "故宫博物院" not in json.dumps(sf, ensure_ascii=False)

        # 6. Grant itinerary read to Device ExpOnly -> succeeds (200), then independently revoke
        #    ONLY itinerary read -> itinerary returns 403 while expense snapshot stays 200!
        st_on, res_on = _control_call(
            state_dir,
            "POST",
            "/control/devices/itinerary-snapshot-permission",
            {"device_id": "paired-exp-only", "can_read_itinerary_snapshot": True},
        )
        assert st_on == 200 and res_on["grant"]["can_read_itinerary_snapshot"] == 1
        st_i_ok, res_i_ok = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_i_ok == 200 and res_i_ok["snapshot"]["revision_id"] == ctx["current_revision_id"]

        st_off, res_off = _control_call(
            state_dir,
            "POST",
            "/control/devices/itinerary-snapshot-permission",
            {"device_id": "paired-exp-only", "can_read_itinerary_snapshot": False},
        )
        assert st_off == 200 and res_off["grant"]["can_read_itinerary_snapshot"] == 0
        st_i_off, res_i_off = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_i_off == 403 and res_i_off == {"ok": False, "error": "unauthorized"}
        st_exp_still, _ = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_exp_only,
        )
        assert st_exp_still == 200

        # 7. Full device revoke on Device ItinOnly -> immediate 403 device_revoked.
        st_rev, _ = _control_call(
            state_dir, "POST", "/control/devices/revoke", {"device_id": "paired-itin-only"}
        )
        assert st_rev == 200
        st_after_rev, res_after_rev = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_itin_only,
        )
        assert st_after_rev == 403 and res_after_rev == {"ok": False, "error": "device_revoked"}
        assert "snapshot" not in res_after_rev
    finally:
        srv.stop()


def test_legacy_pairing_db_with_expense_snapshot_defaults_itinerary_read_off(tmp_path: Path):
    """Pre-upgrade pairing.sqlite (with can_read_expense_snapshot=1) defaults itinerary read OFF."""
    ctx = _init_handoff_trip(tmp_path / "trip-legacy-itin")
    trip_db = Path(ctx["database"])
    state_dir = tmp_path / "pairing-legacy-itin"
    state_dir.mkdir(parents=True, exist_ok=True)
    pairing_db = state_dir / "pairing.sqlite"

    raw_token = "legacy-expense-only-token-987654"
    token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Schema from 29ef665: has can_read_expense_snapshot=1, NO can_read_itinerary_snapshot column!
    with closing(sqlite3.connect(pairing_db)) as db:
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
                paired_device_id TEXT PRIMARY KEY REFERENCES paired_devices(device_id)
                    ON DELETE CASCADE,
                dataset_id TEXT NOT NULL,
                source_device_id TEXT NOT NULL,
                travel_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                can_write INTEGER NOT NULL DEFAULT 1,
                can_lookup_receipt INTEGER NOT NULL DEFAULT 1,
                can_read_expense_snapshot INTEGER NOT NULL DEFAULT 0,
                granted_at TEXT NOT NULL
            );
            """
        )
        db.execute(
            "INSERT INTO paired_devices VALUES ('legacy-exp-1', 'Legacy Exp Phone', ?, 'active', "
            "'2026-12-01T10:00:00+00:00', NULL)",
            (token_sha,),
        )
        db.execute(
            "INSERT INTO device_exchange_grants VALUES "
            "('legacy-exp-1', ?, 'legacy-exp-biz-1', ?, ?, 1, 1, 1, '2026-12-01T10:01:00+00:00')",
            (ctx["dataset_id"], ctx["travel_id"], ctx["branch_id"]),
        )
        db.commit()

    # Offline console reader must read unmigrated DB with can_read_itinerary_snapshot == 0.
    devs, grants = _read_persisted_pairing_db(pairing_db)
    assert len(devs) == 1 and len(grants) == 1
    assert grants[0]["can_read_expense_snapshot"] == 1
    assert grants[0]["can_read_itinerary_snapshot"] == 0

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]
        hdr = {"Authorization": f"Bearer {raw_token}", "X-Device-Id": "legacy-exp-1"}

        # Expense snapshot STILL succeeds (200), but itinerary snapshot MUST be 403 unauthorized!
        st_e, _ = pinned_https_request(
            host, port, "GET", "/exchange/expense-snapshot", expected_cert_sha256=pin, headers=hdr
        )
        assert st_e == 200
        st_i0, res_i0 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr,
        )
        assert st_i0 == 403 and res_i0 == {"ok": False, "error": "unauthorized"}

        # Explicitly granting itinerary read succeeds immediately.
        st_on, _ = _control_call(
            state_dir,
            "POST",
            "/control/devices/itinerary-snapshot-permission",
            {"device_id": "legacy-exp-1", "can_read_itinerary_snapshot": True},
        )
        assert st_on == 200
        st_i1, res_i1 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=hdr,
        )
        assert st_i1 == 200 and len(res_i1["snapshot"]["days"]) == 3
    finally:
        srv.stop()


def test_handoff_cli_itinerary_snapshot_permissions_and_unrelated_db(tmp_path: Path):
    """CLI itinerary-snapshot requires explicit itinerary grant and rejects unrelated SQLite."""
    # Expense-snapshot-only scope MUST reject itinerary-snapshot with unauthorized.
    ctx_exp_only = _init_handoff_trip(tmp_path / "trip-cli-exp-only", allow_expense_snapshot=True)
    denied = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "itinerary-snapshot",
            "--database",
            ctx_exp_only["database"],
            "--scope",
            ctx_exp_only["scope_config"],
            "--travel-id",
            ctx_exp_only["travel_id"],
            "--branch-id",
            ctx_exp_only["branch_id"],
            "--source-device-id",
            ctx_exp_only["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert denied.returncode == 1
    assert json.loads(denied.stdout.decode("utf-8")) == {"ok": False, "error": "unauthorized"}

    # Non-boolean can_read_itinerary_snapshot ("true") fails closed as invalid_scope_config.
    base_scope = json.loads(Path(ctx_exp_only["scope_config"]).read_text(encoding="utf-8"))
    bad_scope = tmp_path / "bad-itin-scope.json"
    bad_scope.write_text(
        json.dumps({**base_scope, "can_read_itinerary_snapshot": "true"}), encoding="utf-8"
    )
    bad_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "itinerary-snapshot",
            "--database",
            ctx_exp_only["database"],
            "--scope",
            str(bad_scope),
            "--travel-id",
            ctx_exp_only["travel_id"],
            "--branch-id",
            ctx_exp_only["branch_id"],
            "--source-device-id",
            ctx_exp_only["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert bad_proc.returncode == 1
    assert json.loads(bad_proc.stdout.decode("utf-8")) == {
        "ok": False,
        "error": "invalid_scope_config",
    }

    # Explicit --allow-itinerary-snapshot succeeds on authorized branch & rejects fork branch.
    ctx = _init_handoff_trip(tmp_path / "trip-cli-itin", allow_itinerary_snapshot=True)
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "itinerary-snapshot",
            "--database",
            ctx["database"],
            "--scope",
            ctx["scope_config"],
            "--travel-id",
            ctx["travel_id"],
            "--branch-id",
            ctx["branch_id"],
            "--source-device-id",
            ctx["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr.decode("utf-8", errors="replace")
    snap = json.loads(ok_proc.stdout.decode("utf-8"))
    assert snap["ok"] is True
    assert snap["access_mode"] == "read_only"
    assert snap["snapshot"]["revision_id"] == ctx["current_revision_id"]
    assert [d["day"] for d in snap["snapshot"]["days"]] == [1, 2, 3]

    fork_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "itinerary-snapshot",
            "--database",
            ctx["database"],
            "--scope",
            ctx["scope_config"],
            "--travel-id",
            ctx["travel_id"],
            "--branch-id",
            ctx["fork_branch_id"],
            "--source-device-id",
            ctx["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert fork_proc.returncode == 1
    assert json.loads(fork_proc.stdout.decode("utf-8")) == {"ok": False, "error": "unauthorized"}

    # Unrelated SQLite file rejected without modifying bytes.
    unrelated = tmp_path / "unrelated-itin.sqlite"
    with closing(sqlite3.connect(unrelated)) as db:
        db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
        db.execute("INSERT INTO notes(body) VALUES ('personal')")
        db.commit()
    before_sha = hashlib.sha256(unrelated.read_bytes()).hexdigest()
    unrel_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "itinerary-snapshot",
            "--database",
            str(unrelated),
            "--scope",
            ctx["scope_config"],
            "--travel-id",
            ctx["travel_id"],
            "--branch-id",
            ctx["branch_id"],
            "--source-device-id",
            ctx["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert unrel_proc.returncode == 1
    assert hashlib.sha256(unrelated.read_bytes()).hexdigest() == before_sha
