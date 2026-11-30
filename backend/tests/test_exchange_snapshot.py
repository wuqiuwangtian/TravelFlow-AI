"""Verification suite for travelflow.expense-snapshot-candidate 0.1.0-candidate.1.

Covers:
1. All normative vectors & canonical digests in contracts/expense-snapshot-candidate/.
2. Single-transaction WAL consistent read when a concurrent write commits mid-read.
3. Corrupted itinerary JSON fail-closed behavior (invalid_target_state).
4. Full paired HTTPS GET /exchange/expense-snapshot authorization, revocation,
   empty branch, cross-branch isolation, multi-origin read-only invariant, and
   query-string injection rejection.
5. Isolated CLI repro entry (exchange_trip_handoff.py expense-snapshot).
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

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
CONTRACT_DIR = REPO_ROOT / "contracts" / "expense-snapshot-candidate"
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

from app.services.exchange_receive import (  # noqa: E402
    CANONICAL_PROFILE,
    ExchangeReceiveScope,
    receive_expense_create,
)
from app.services.exchange_snapshot import (  # noqa: E402
    MAX_SAFE_INTEGER,
    MIN_SAFE_INTEGER,
    read_authorized_expense_snapshot,
)
from app.storage.database import create_connection  # noqa: E402
from app.storage.session_store import SessionStore  # noqa: E402


def _init_handoff_trip(work_dir: Path, *, allow_expense_snapshot: bool = False) -> dict:
    cmd = [sys.executable, str(HANDOFF_CLI), "init-trip", "--work-dir", str(work_dir)]
    if allow_expense_snapshot:
        cmd.append("--allow-expense-snapshot")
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
            "device_name": f"Snapshot Test {paired_device_id}",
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
    title: str = "机场快轨",
    category: str = "transport",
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
                "notes": "只读快照实测",
                "receipt_ids": [],
                "allow_shared_receipts": False,
                "budget_item_id": None,
                "settles_budget": False,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_contract_normative_vectors_and_canonical_digests(tmp_path: Path):
    """Execute every scenario in contracts/expense-snapshot-candidate/normative-vectors.json."""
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
                    "checkpoint_id, created_at) "
                    "VALUES (?, ?, ?, 'fixture', 'L2_standard', 'itinerary_edit', NULL, "
                    "'2026-11-21T14:12:00')",
                    (v["id"], inp["branch_id"], v["seq"]),
                )
                await conn.execute(
                    "INSERT INTO plans(version_id, markdown, citations, todos, searched_at, "
                    "itinerary, requirements) VALUES (?, '# fixture', '[]', '[]', NULL, ?, '{}')",
                    (
                        v["id"],
                        json.dumps(v["itinerary"], ensure_ascii=False)
                        if v["itinerary"] is not None
                        else None,
                    ),
                )
            for r in inp["receipts"]:
                await conn.execute(
                    "INSERT INTO exchange_operation_receipts("
                    "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                    "intent_sha256, canonical_intent_json, effect, result_version_id, "
                    "session_id, branch_id, entity_id, origin_direction, committed_at"
                    ") VALUES (?, ?, ?, 'expense.create', ?, ?, '{}', 'changed', ?, ?, ?, ?, "
                    "'received', '2026-11-21T14:13:00Z')",
                    (
                        inp["dataset_id"],
                        r["source_device_id"],
                        r["operation_id"],
                        CANONICAL_PROFILE,
                        "a" * 64,
                        r["result_version_id"],
                        inp["travel_id"],
                        inp["branch_id"],
                        r["entity_id"],
                    ),
                )
            await conn.commit()

            store = SessionStore(conn)
            actual = await read_authorized_expense_snapshot(
                store,
                dataset_id=inp["dataset_id"],
                travel_id=inp["travel_id"],
                branch_id=inp["branch_id"],
                requesting_source_device_id=inp["requesting_source_device_id"],
            )
            assert actual == sc["expected"]["response"], f"Mismatch on scenario {sc['id']}"
            if actual["ok"] is True:
                assert actual["access_mode"] == "read_only"
                for exp in actual["snapshot"]["expenses"]:
                    assert exp["mobile_editable"] is False
                    assert MIN_SAFE_INTEGER <= exp["amount_cents"] <= MAX_SAFE_INTEGER
                for k, v in actual["snapshot"]["ledger_summary"].items():
                    if k not in ("currency", "is_complete_trip_total") and v is not None:
                        assert MIN_SAFE_INTEGER <= v <= MAX_SAFE_INTEGER
                digest_key = f"snap-{sc['id'].lower()}"
                if digest_key in digest_by_id:
                    assert actual["snapshot"]["snapshot_sha256"] == digest_by_id[digest_key]
            else:
                assert "snapshot" not in actual
        finally:
            await conn.close()


async def _run_single_version_snapshot(
    tmp_path: Path,
    name: str,
    itinerary: dict,
    *,
    seq: int = 1,
) -> dict:
    db_path = tmp_path / f"{name}.sqlite"
    conn = await create_connection(db_path)
    try:
        await conn.execute(
            "INSERT INTO sessions(id, title, created_at, updated_at, archived) "
            "VALUES ('t1', '测试旅行', '2026-11-21T14:00:00', '2026-11-21T14:12:00', 0)"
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
            "itinerary, requirements) VALUES ('v1', '# f', '[]', '[]', NULL, ?, '{}')",
            (json.dumps(itinerary, ensure_ascii=False),),
        )
        await conn.commit()
        return await read_authorized_expense_snapshot(
            SessionStore(conn),
            dataset_id="ds-test",
            travel_id="t1",
            branch_id="b1",
            requesting_source_device_id="dev-a",
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_mixed_currency_and_unknown_adjustments_never_counted_as_cny(tmp_path: Path):
    """Foreign or unknown-currency adjustments must never be aggregated into CNY totals."""
    cny_exp = {
        "id": "e-cny",
        "title": "地铁",
        "amount_cents": 10000,
        "currency": "CNY",
        "category": "transport",
        "notes": "",
        "created_at": "2026-11-21T10:00:00",
        "updated_at": "2026-11-21T10:00:00",
    }
    usd_exp = {
        "id": "e-usd",
        "title": "Taxi",
        "amount_cents": 2500,
        "currency": "USD",
        "category": "transport",
        "notes": "",
        "created_at": "2026-11-21T10:00:00",
        "updated_at": "2026-11-21T10:00:00",
    }
    invalid_exp = {
        "id": "e-bad",
        "title": "   ",
        "amount_cents": 500,
        "currency": "CNY",
        "category": "other",
    }

    # 1. Explicit currency: null / "" / USD, currency_mismatch (CNY on USD exp), invalid parent.
    res = await _run_single_version_snapshot(
        tmp_path,
        "mixed-all-edge",
        {
            "expenses": [cny_exp, usd_exp, invalid_exp],
            "adjustments": [
                {
                    "id": "a-null",
                    "expense_id": "e-cny",
                    "kind": "refund",
                    "amount_cents": 100,
                    "status": "received",
                    "currency": None,
                },
                {
                    "id": "a-empty",
                    "expense_id": "e-cny",
                    "kind": "reimbursement",
                    "amount_cents": 200,
                    "status": "pending",
                    "currency": "",
                },
                {
                    "id": "a-mismatch",
                    "expense_id": "e-usd",
                    "kind": "refund",
                    "amount_cents": 300,
                    "status": "received",
                    "currency": "CNY",
                },
                {
                    "id": "a-bad-parent",
                    "expense_id": "e-bad",
                    "kind": "refund",
                    "amount_cents": 400,
                    "status": "pending",
                },
            ],
        },
    )
    assert res["ok"] is True
    ls = res["snapshot"]["ledger_summary"]
    cov = res["snapshot"]["coverage"]
    assert ls["included_cny_paid_cents"] == 10000
    assert ls["excluded_adjustment_count"] == 4
    assert ls["is_complete_trip_total"] is False
    for field in (
        "paid_cents",
        "refunded_cents",
        "reimbursed_cents",
        "pending_refund_cents",
        "pending_reimbursement_cents",
        "net_expense_cents",
        "net_outlay_cents",
        "over_recovered_cents",
    ):
        assert ls[field] is None, field
    assert cov["is_complete_adjustment_set"] is False
    assert "excluded_adjustments_present" in cov["warnings"]
    assert [(a["id"], a["reason"]) for a in cov["excluded_adjustments"]] == [
        ("a-null", "unknown_currency"),
        ("a-empty", "unknown_currency"),
        ("a-mismatch", "currency_mismatch"),
        ("a-bad-parent", "unknown_currency"),
    ]

    # Duplicate parent identifiers cannot establish the currency of a legacy refund.
    ambiguous = await _run_single_version_snapshot(
        tmp_path,
        "duplicate-parent-currency",
        {
            "expenses": [cny_exp, {**usd_exp, "id": "e-cny"}],
            "adjustments": [
                {"expense_id": "e-cny", "kind": "refund", "amount_cents": 100, "status": "received"}
            ],
        },
    )
    assert ambiguous["snapshot"]["ledger_summary"]["refunded_cents"] is None
    assert (
        ambiguous["snapshot"]["coverage"]["excluded_adjustments"][0]["reason"] == "unknown_currency"
    )

    # 2. Pure-CNY legacy branch with unmatched adjustment (no currency field) matches ledger-v1.
    res_legacy = await _run_single_version_snapshot(
        tmp_path,
        "pure-cny-legacy-orphan",
        {
            "expenses": [],
            "adjustments": [
                {
                    "id": "a-legacy",
                    "expense_id": "missing",
                    "kind": "refund",
                    "amount_cents": 200,
                    "status": "received",
                }
            ],
        },
    )
    assert res_legacy["ok"] is True
    ls_leg = res_legacy["snapshot"]["ledger_summary"]
    assert ls_leg["refunded_cents"] == 200
    assert ls_leg["net_expense_cents"] == -200
    assert ls_leg["net_outlay_cents"] == -200
    assert ls_leg["is_complete_trip_total"] is True


@pytest.mark.asyncio
async def test_js_safe_integer_bounds_for_all_amounts_and_final_nets(tmp_path: Path):
    """Every emitted integer, including negative net_expense/net_outlay, must stay JS-safe."""
    base_exp = {
        "id": "e1",
        "title": "大额样本",
        "amount_cents": 1,
        "currency": "CNY",
        "category": "other",
        "notes": "",
        "created_at": "2026-11-21T10:00:00",
        "updated_at": "2026-11-21T10:00:00",
    }

    # 1. Exact MIN_SAFE_INTEGER on net_expense_cents (-9007199254740991) succeeds.
    res_net_exp_ok = await _run_single_version_snapshot(
        tmp_path,
        "safe-net-exp-ok",
        {
            "expenses": [],
            "adjustments": [
                {
                    "id": "r1",
                    "expense_id": "legacy-1",
                    "kind": "refund",
                    "amount_cents": MAX_SAFE_INTEGER,
                    "status": "received",
                    "currency": "CNY",
                }
            ],
        },
    )
    assert res_net_exp_ok["ok"] is True
    assert res_net_exp_ok["snapshot"]["ledger_summary"]["net_expense_cents"] == MIN_SAFE_INTEGER
    assert res_net_exp_ok["snapshot"]["ledger_summary"]["net_outlay_cents"] == MIN_SAFE_INTEGER

    # 2. net_outlay_cents underflow (-9007199254740992) fails closed even when every sum is safe.
    res_net_out_bad = await _run_single_version_snapshot(
        tmp_path,
        "safe-net-out-bad",
        {
            "expenses": [],
            "adjustments": [
                {
                    "id": "r1",
                    "expense_id": "legacy-1",
                    "kind": "refund",
                    "amount_cents": MAX_SAFE_INTEGER,
                    "status": "received",
                    "currency": "CNY",
                },
                {
                    "id": "b1",
                    "expense_id": "legacy-2",
                    "kind": "reimbursement",
                    "amount_cents": 1,
                    "status": "received",
                    "currency": "CNY",
                },
            ],
        },
    )
    assert res_net_out_bad == {"ok": False, "error": "invalid_target_state"}

    # 3. refunded_cents sum overflow (> MAX_SAFE_INTEGER) fails closed.
    res_ref_over = await _run_single_version_snapshot(
        tmp_path,
        "safe-ref-over",
        {
            "expenses": [base_exp],
            "adjustments": [
                {
                    "id": "r1",
                    "expense_id": "e1",
                    "kind": "refund",
                    "amount_cents": MAX_SAFE_INTEGER,
                    "status": "received",
                    "currency": "CNY",
                },
                {
                    "id": "r2",
                    "expense_id": "legacy-2",
                    "kind": "refund",
                    "amount_cents": 1,
                    "status": "received",
                    "currency": "CNY",
                },
            ],
        },
    )
    assert res_ref_over == {"ok": False, "error": "invalid_target_state"}

    # 4. pending_refund_cents overflow (> MAX_SAFE_INTEGER) fails closed.
    res_pend_over = await _run_single_version_snapshot(
        tmp_path,
        "safe-pend-over",
        {
            "expenses": [base_exp],
            "adjustments": [
                {
                    "id": "p1",
                    "expense_id": "e1",
                    "kind": "refund",
                    "amount_cents": MAX_SAFE_INTEGER,
                    "status": "pending",
                    "currency": "CNY",
                },
                {
                    "id": "p2",
                    "expense_id": "e1",
                    "kind": "refund",
                    "amount_cents": 1,
                    "status": "pending",
                    "currency": "CNY",
                },
            ],
        },
    )
    assert res_pend_over == {"ok": False, "error": "invalid_target_state"}

    # 5. revision_seq > MAX_SAFE_INTEGER fails closed.
    res_seq_over = await _run_single_version_snapshot(
        tmp_path,
        "safe-seq-over",
        {"expenses": [], "adjustments": []},
        seq=MAX_SAFE_INTEGER + 1,
    )
    assert res_seq_over == {"ok": False, "error": "invalid_target_state"}


@pytest.mark.asyncio
async def test_consistent_read_isolates_concurrent_write_mid_snapshot(tmp_path: Path):
    """A concurrent write committing between reading versions and plans MUST NOT tear snapshot."""
    ctx = _init_handoff_trip(tmp_path / "trip-concurrent")
    db_path = Path(ctx["database"])
    conn_read = await create_connection(db_path)
    conn_write = await create_connection(db_path)
    try:
        store_read = SessionStore(conn_read)
        store_write = SessionStore(conn_write)
        v_after_write: list[str] = []

        async def _commit_concurrent_expense(head_rev: str) -> None:
            assert head_rev == ctx["current_revision_id"]
            raw = _make_create_bytes(
                dataset_id=ctx["dataset_id"],
                source_device_id="mobile-concurrent-1",
                operation_id="op-concurrent-write-1",
                travel_id=ctx["travel_id"],
                branch_id=ctx["branch_id"],
                entity_id="concurrent-metro-1",
                expected_revision_id=head_rev,
                amount_cents=1723,
            )
            scope = ExchangeReceiveScope(
                dataset_id=ctx["dataset_id"],
                authorized_devices=frozenset({"mobile-concurrent-1"}),
                authorized_targets=frozenset({(ctx["travel_id"], ctx["branch_id"])}),
                can_write=True,
                can_lookup_receipt=True,
            )
            res = await receive_expense_create(store_write, raw, scope=scope)
            assert res["ok"] is True and res["state"] == "committed"
            v_after_write.append(str(res["receipt"]["result_revision_id"]))

        snap_during = await read_authorized_expense_snapshot(
            store_read,
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
            requesting_source_device_id="mobile-concurrent-1",
            on_after_head_read=_commit_concurrent_expense,
        )
        assert len(v_after_write) == 1
        assert snap_during["ok"] is True
        # Snapshot taken before the concurrent write MUST see ONLY v1's revision + 1 expense!
        s1 = snap_during["snapshot"]
        assert s1["revision_id"] == ctx["current_revision_id"]
        assert s1["revision_seq"] == 3
        assert [e["id"] for e in s1["expenses"]] == ["d1-fictional-lunch"]
        assert s1["ledger_summary"]["paid_cents"] == 8635

        # Subsequent snapshot sees the newly committed version + 2 expenses consistently.
        snap_after = await read_authorized_expense_snapshot(
            store_read,
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
            requesting_source_device_id="mobile-concurrent-1",
        )
        assert snap_after["ok"] is True
        s2 = snap_after["snapshot"]
        assert s2["revision_id"] == v_after_write[0]
        assert s2["revision_seq"] == 4
        assert [(e["id"], e["amount_cents"]) for e in s2["expenses"]] == [
            ("d1-fictional-lunch", 8635),
            ("concurrent-metro-1", 1723),
        ]
        assert s2["ledger_summary"]["paid_cents"] == 8635 + 1723
        assert s2["expenses"][1]["origin"]["source_kind"] == "mobile_self"
        assert s2["expenses"][1]["mobile_editable"] is False
    finally:
        await conn_write.close()
        await conn_read.close()


@pytest.mark.asyncio
async def test_corrupted_itinerary_json_fails_closed(tmp_path: Path):
    """Duplicate JSON keys in plans.itinerary must fail closed with invalid_target_state."""
    ctx = _init_handoff_trip(tmp_path / "trip-corrupt")
    db_path = Path(ctx["database"])
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            'UPDATE plans SET itinerary = \'{"expenses":[],"expenses":[]}\' WHERE version_id = ?',
            (ctx["current_revision_id"],),
        )
        db.commit()

    conn = await create_connection(db_path)
    try:
        res = await read_authorized_expense_snapshot(
            SessionStore(conn),
            dataset_id=ctx["dataset_id"],
            travel_id=ctx["travel_id"],
            branch_id=ctx["branch_id"],
            requesting_source_device_id="mobile-1",
        )
        assert res == {"ok": False, "error": "invalid_target_state"}
    finally:
        await conn.close()


def test_paired_https_expense_snapshot_auth_branch_isolation_multi_origin_and_revoke(
    tmp_path: Path,
):
    """End-to-end paired HTTPS verification for GET /exchange/expense-snapshot."""
    ctx = _init_handoff_trip(tmp_path / "trip-https-snap")
    trip_db = Path(ctx["database"])
    state_dir = tmp_path / "pairing-snap"

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]

        # 1. Unauthenticated request -> 401 unauthorized.
        st_noauth, res_noauth = pinned_https_request(
            host, port, "GET", "/exchange/expense-snapshot", expected_cert_sha256=pin
        )
        assert st_noauth == 401 and res_noauth == {"ok": False, "error": "unauthorized"}

        hdr_a = _pair_device(state_dir, host, port, pin, paired_device_id="paired-snap-A")
        hdr_b = _pair_device(state_dir, host, port, pin, paired_device_id="paired-snap-B")
        hdr_fork = _pair_device(state_dir, host, port, pin, paired_device_id="paired-snap-fork")
        hdr_noread = _pair_device(state_dir, host, port, pin, paired_device_id="paired-snap-noread")

        # 2. Paired but NOT authorized for trip -> 403 exchange_not_authorized.
        st_unb, res_unb = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_unb == 403 and res_unb == {"ok": False, "error": "exchange_not_authorized"}

        # Bind A & B to primary, Fork to fork branch, NoSnap with legacy default (off),
        # and SnapOnly with ONLY snapshot read (no write/lookup).
        # First bind Device A WITHOUT can_read_expense_snapshot to confirm default is OFF.
        st_def, res_def = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-snap-A",
                "dataset_id": ctx["dataset_id"],
                "source_device_id": "biz-snap-A",
                "travel_id": ctx["travel_id"],
                "branch_id": ctx["branch_id"],
                "can_write": True,
                "can_lookup_receipt": True,
            },
        )
        assert st_def == 200 and res_def["grant"]["can_read_expense_snapshot"] == 0
        st_def_read, res_def_read = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_def_read == 403 and res_def_read == {"ok": False, "error": "unauthorized"}

        # Explicitly grant snapshot read via dedicated /control/devices/snapshot-permission.
        st_sp_on, res_sp_on = _control_call(
            state_dir,
            "POST",
            "/control/devices/snapshot-permission",
            {"device_id": "paired-snap-A", "can_read_expense_snapshot": True},
        )
        assert st_sp_on == 200 and res_sp_on["grant"]["can_read_expense_snapshot"] == 1

        for dev_id, src_id, branch_id, can_write, can_lookup, can_snap in (
            ("paired-snap-B", "biz-snap-B", ctx["branch_id"], True, True, True),
            ("paired-snap-fork", "biz-snap-fork", ctx["fork_branch_id"], True, True, True),
            ("paired-snap-noread", "biz-snap-noread", ctx["branch_id"], True, True, False),
        ):
            st_b, _ = _control_call(
                state_dir,
                "POST",
                "/control/devices/bind-exchange",
                {
                    "device_id": dev_id,
                    "dataset_id": ctx["dataset_id"],
                    "source_device_id": src_id,
                    "travel_id": ctx["travel_id"],
                    "branch_id": branch_id,
                    "can_write": can_write,
                    "can_lookup_receipt": can_lookup,
                    "can_read_expense_snapshot": can_snap,
                },
            )
            assert st_b == 200

        # Active trip grant WITH can_write=True & can_lookup_receipt=True but
        # can_read_expense_snapshot=False MUST still be rejected with 403 unauthorized.
        st_nr, res_nr = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_noread,
        )
        assert st_nr == 403 and res_nr == {"ok": False, "error": "unauthorized"}

        # Query-string branch override attempt MUST NOT be accepted -> 404.
        st_qs, _ = pinned_https_request(
            host,
            port,
            "GET",
            f"/exchange/expense-snapshot?branch_id={ctx['fork_branch_id']}",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_qs == 404

        # 3. Empty fork branch returns 0 expenses, 0 cents, complete coverage (no leakage).
        st_fe, res_fe = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_fork,
        )
        assert st_fe == 200 and res_fe["ok"] is True
        assert res_fe["access_mode"] == "read_only"
        s_fork_empty = res_fe["snapshot"]
        assert s_fork_empty["branch_id"] == ctx["fork_branch_id"]
        assert s_fork_empty["revision_id"] == ctx["fork_revision_id"]
        assert s_fork_empty["expenses"] == []
        assert s_fork_empty["ledger_summary"]["paid_cents"] == 0
        assert s_fork_empty["coverage"]["status"] == "complete"

        # 4. Write a 5555-cent expense ONLY to the fork branch -> must NOT leak into primary!
        st_fc, res_fc = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=ctx["dataset_id"],
                source_device_id="biz-snap-fork",
                operation_id="op-fork-only-1",
                travel_id=ctx["travel_id"],
                branch_id=ctx["fork_branch_id"],
                entity_id="fork-only-dinner",
                expected_revision_id=ctx["fork_revision_id"],
                amount_cents=5555,
                title="备选分支晚餐",
                category="meal",
            ),
            headers=hdr_fork,
        )
        assert st_fc == 200 and res_fc["ok"] is True
        v_fork_2 = res_fc["receipt"]["result_revision_id"]

        # Primary branch snapshot still sees ONLY D1 8635 cents (zero fork leakage).
        st_p0, res_p0 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_p0 == 200 and res_p0["ok"] is True
        s_p0 = res_p0["snapshot"]
        assert s_p0["branch_id"] == ctx["branch_id"]
        assert s_p0["revision_id"] == ctx["current_revision_id"]
        assert [(e["id"], e["amount_cents"]) for e in s_p0["expenses"]] == [
            ("d1-fictional-lunch", 8635)
        ]
        assert s_p0["ledger_summary"]["paid_cents"] == 8635
        assert s_p0["coverage"]["status"] == "partial_fields"
        assert s_p0["coverage"]["omitted_expense_fields"] == ["receipt_ids"]
        assert s_p0["expenses"][0]["mobile_editable"] is False

        # 5. Add expenses from Device A (1723) and Device B (3200) on primary branch.
        st_ca, res_ca = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=ctx["dataset_id"],
                source_device_id="biz-snap-A",
                operation_id="op-primary-A-1",
                travel_id=ctx["travel_id"],
                branch_id=ctx["branch_id"],
                entity_id="primary-A-metro",
                expected_revision_id=ctx["current_revision_id"],
                amount_cents=1723,
                title="机场快轨",
            ),
            headers=hdr_a,
        )
        assert st_ca == 200
        v_p1 = res_ca["receipt"]["result_revision_id"]

        st_cb, res_cb = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=_make_create_bytes(
                dataset_id=ctx["dataset_id"],
                source_device_id="biz-snap-B",
                operation_id="op-primary-B-1",
                travel_id=ctx["travel_id"],
                branch_id=ctx["branch_id"],
                entity_id="primary-B-ticket",
                expected_revision_id=v_p1,
                amount_cents=3200,
                title="故宫门票",
                category="ticket",
            ),
            headers=hdr_b,
        )
        assert st_cb == 200
        v_p2 = res_cb["receipt"]["result_revision_id"]

        # Multi-origin snapshot for Device A: all 3 read-only; only A gets origin_operation.
        st_pa, res_pa = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_pa == 200 and res_pa["access_mode"] == "read_only"
        s_pa = res_pa["snapshot"]
        assert s_pa["revision_id"] == v_p2
        assert s_pa["ledger_summary"]["paid_cents"] == 8635 + 1723 + 3200
        assert [
            (e["id"], e["origin"]["source_kind"], e["mobile_editable"]) for e in s_pa["expenses"]
        ] == [
            ("d1-fictional-lunch", "desktop_local", False),
            ("primary-A-metro", "mobile_self", False),
            ("primary-B-ticket", "mobile_other", False),
        ]
        assert s_pa["expenses"][0]["origin"]["origin_operation"] is None
        assert s_pa["expenses"][1]["origin"]["origin_operation"] == {
            "dataset_id": ctx["dataset_id"],
            "source_device_id": "biz-snap-A",
            "operation_id": "op-primary-A-1",
        }
        assert s_pa["expenses"][2]["origin"]["origin_operation"] is None

        # Fork snapshot still sees ONLY fork expense (5555), zero primary leakage!
        st_f2, res_f2 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_fork,
        )
        assert st_f2 == 200
        assert res_f2["snapshot"]["revision_id"] == v_fork_2
        assert [(e["id"], e["amount_cents"]) for e in res_f2["snapshot"]["expenses"]] == [
            ("fork-only-dinner", 5555)
        ]

        # 6. Independently revoke snapshot read for Device A -> snapshot 403 unauthorized while
        #    receipt.lookup still succeeds (200 OK).
        st_sp_off, res_sp_off = _control_call(
            state_dir,
            "POST",
            "/control/devices/snapshot-permission",
            {"device_id": "paired-snap-A", "can_read_expense_snapshot": False},
        )
        assert st_sp_off == 200 and res_sp_off["grant"]["can_read_expense_snapshot"] == 0
        st_after_sp_off, res_after_sp_off = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_after_sp_off == 403 and res_after_sp_off == {
            "ok": False,
            "error": "unauthorized",
        }
        assert "snapshot" not in res_after_sp_off
        st_lk_still, res_lk_still = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=json.dumps(
                {
                    "profile": "p1-host-query-1",
                    "kind": "receipt.lookup",
                    "operation": {
                        "dataset_id": ctx["dataset_id"],
                        "source_device_id": "biz-snap-A",
                        "operation_id": "op-primary-A-1",
                    },
                }
            ).encode("utf-8"),
            headers=hdr_a,
        )
        assert st_lk_still == 200 and res_lk_still["state"] == "committed"

        # 7. Revoke Device A -> immediate 403 device_revoked with zero snapshot data.
        st_rev, _ = _control_call(
            state_dir, "POST", "/control/devices/revoke", {"device_id": "paired-snap-A"}
        )
        assert st_rev == 200
        st_after_rev, res_after_rev = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_a,
        )
        assert st_after_rev == 403 and res_after_rev == {"ok": False, "error": "device_revoked"}
        assert "snapshot" not in res_after_rev
    finally:
        srv.stop()


def test_legacy_pairing_db_migration_defaults_snapshot_off_and_supports_snapshot_only_grant(
    tmp_path: Path,
):
    """Pre-upgrade pairing.sqlite grants default snapshot read OFF; snapshot-only grant works."""
    ctx = _init_handoff_trip(tmp_path / "trip-legacy-mig")
    trip_db = Path(ctx["database"])
    state_dir = tmp_path / "pairing-legacy"
    state_dir.mkdir(parents=True, exist_ok=True)
    pairing_db = state_dir / "pairing.sqlite"

    raw_token = "legacy-device-token-secret-123456"
    token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Create an OLD schema pairing.sqlite WITHOUT can_read_expense_snapshot!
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
                granted_at TEXT NOT NULL
            );
            """
        )
        db.execute(
            "INSERT INTO paired_devices VALUES ('legacy-dev-1', 'Legacy Phone', ?, 'active', "
            "'2026-11-27T10:00:00+00:00', NULL)",
            (token_sha,),
        )
        db.execute(
            "INSERT INTO device_exchange_grants VALUES "
            "('legacy-dev-1', ?, 'legacy-biz-1', ?, ?, 1, 1, '2026-11-27T10:01:00+00:00')",
            (ctx["dataset_id"], ctx["travel_id"], ctx["branch_id"]),
        )
        db.commit()

    # Console offline reader must read the UNMIGRATED legacy pairing.sqlite with snapshot OFF (0).
    from desktop.lan_sync import _read_persisted_pairing_db

    leg_devs, leg_grants = _read_persisted_pairing_db(pairing_db)
    assert len(leg_devs) == 1 and len(leg_grants) == 1
    assert leg_grants[0]["can_read_expense_snapshot"] == 0

    srv = ForegroundPairingServer(state_dir, bind_host="127.0.0.1", port=0, trip_db=trip_db)
    info = srv.start()
    try:
        host, port, pin = info["lan_host"], info["lan_port"], info["cert_sha256"]
        hdr_legacy = {"Authorization": f"Bearer {raw_token}", "X-Device-Id": "legacy-dev-1"}

        # 1. Migrated legacy grant MUST default can_read_expense_snapshot=0 -> 403 unauthorized.
        st_snap0, res_snap0 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_legacy,
        )
        assert st_snap0 == 403 and res_snap0 == {"ok": False, "error": "unauthorized"}

        # Legacy receipt.lookup STILL works (200 OK, not_found).
        st_lk0, res_lk0 = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=json.dumps(
                {
                    "profile": "p1-host-query-1",
                    "kind": "receipt.lookup",
                    "operation": {
                        "dataset_id": ctx["dataset_id"],
                        "source_device_id": "legacy-biz-1",
                        "operation_id": "op-never-existed",
                    },
                }
            ).encode("utf-8"),
            headers=hdr_legacy,
        )
        assert st_lk0 == 200 and res_lk0["state"] == "not_found_at_settled_read"

        # 2. Explicitly grant snapshot read -> 200 OK!
        st_on, res_on = _control_call(
            state_dir,
            "POST",
            "/control/devices/snapshot-permission",
            {"device_id": "legacy-dev-1", "can_read_expense_snapshot": True},
        )
        assert st_on == 200 and res_on["grant"]["can_read_expense_snapshot"] == 1
        st_snap1, res_snap1 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_legacy,
        )
        assert st_snap1 == 200 and res_snap1["snapshot"]["ledger_summary"]["paid_cents"] == 8635

        # 3. A snapshot-only grant (can_write=False, can_lookup_receipt=False,
        #    can_read_expense_snapshot=True) can read snapshot but CANNOT write or lookup!
        hdr_ro = _pair_device(state_dir, host, port, pin, paired_device_id="paired-snap-only")
        st_b_ro, _ = _control_call(
            state_dir,
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": "paired-snap-only",
                "dataset_id": ctx["dataset_id"],
                "source_device_id": "biz-snap-only",
                "travel_id": ctx["travel_id"],
                "branch_id": ctx["branch_id"],
                "can_write": False,
                "can_lookup_receipt": False,
                "can_read_expense_snapshot": True,
            },
        )
        assert st_b_ro == 200
        st_ro_snap, res_ro_snap = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=hdr_ro,
        )
        assert st_ro_snap == 200 and res_ro_snap["ok"] is True
        st_ro_lk, res_ro_lk = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=json.dumps(
                {
                    "profile": "p1-host-query-1",
                    "kind": "receipt.lookup",
                    "operation": {
                        "dataset_id": ctx["dataset_id"],
                        "source_device_id": "biz-snap-only",
                        "operation_id": "op-never-existed",
                    },
                }
            ).encode("utf-8"),
            headers=hdr_ro,
        )
        assert st_ro_lk == 403 and res_ro_lk == {"ok": False, "error": "unauthorized"}
    finally:
        srv.stop()


def test_handoff_cli_expense_snapshot_authorized_unauthorized_and_unrelated_db(tmp_path: Path):
    """CLI expense-snapshot requires explicit snapshot grant; legacy/default scope stays OFF."""
    # Default init-trip sets can_read_expense_snapshot=False -> rejected with unauthorized.
    ctx_default = _init_handoff_trip(tmp_path / "trip-cli-default-off")
    def_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
            "--database",
            ctx_default["database"],
            "--scope",
            ctx_default["scope_config"],
            "--travel-id",
            ctx_default["travel_id"],
            "--branch-id",
            ctx_default["branch_id"],
            "--source-device-id",
            ctx_default["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert def_proc.returncode == 1
    assert json.loads(def_proc.stdout.decode("utf-8")) == {"ok": False, "error": "unauthorized"}

    # Legacy 5-key scope.json (without can_read_expense_snapshot) ALSO defaults OFF -> unauthorized.
    legacy_scope_doc = json.loads(Path(ctx_default["scope_config"]).read_text(encoding="utf-8"))
    legacy_scope_doc.pop("can_read_expense_snapshot", None)
    legacy_scope = tmp_path / "legacy-5-key-scope.json"
    legacy_scope.write_text(json.dumps(legacy_scope_doc), encoding="utf-8")
    leg_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
            "--database",
            ctx_default["database"],
            "--scope",
            str(legacy_scope),
            "--travel-id",
            ctx_default["travel_id"],
            "--branch-id",
            ctx_default["branch_id"],
            "--source-device-id",
            ctx_default["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert leg_proc.returncode == 1
    assert json.loads(leg_proc.stdout.decode("utf-8")) == {"ok": False, "error": "unauthorized"}

    # Non-boolean can_read_expense_snapshot ("true") must fail closed as invalid_scope_config.
    bad_bool_scope = tmp_path / "bad-bool-scope.json"
    bad_bool_scope.write_text(
        json.dumps({**legacy_scope_doc, "can_read_expense_snapshot": "true"}),
        encoding="utf-8",
    )
    bad_bool_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
            "--database",
            ctx_default["database"],
            "--scope",
            str(bad_bool_scope),
            "--travel-id",
            ctx_default["travel_id"],
            "--branch-id",
            ctx_default["branch_id"],
            "--source-device-id",
            ctx_default["authorized_devices"][0],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert bad_bool_proc.returncode == 1
    assert json.loads(bad_bool_proc.stdout.decode("utf-8")) == {
        "ok": False,
        "error": "invalid_scope_config",
    }

    # Explicit --allow-expense-snapshot enables reading authorized branch snapshot.
    ctx = _init_handoff_trip(tmp_path / "trip-cli-snap", allow_expense_snapshot=True)
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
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
    assert snap["snapshot"]["ledger_summary"]["paid_cents"] == 8635
    assert snap["snapshot"]["revision_id"] == ctx["current_revision_id"]

    # Unauthorized fork branch rejected by scope.
    unauth_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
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
    assert unauth_proc.returncode == 1
    assert json.loads(unauth_proc.stdout.decode("utf-8")) == {"ok": False, "error": "unauthorized"}

    # Unrelated SQLite file rejected without modifying bytes.
    unrelated = tmp_path / "unrelated.sqlite"
    with closing(sqlite3.connect(unrelated)) as db:
        db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
        db.execute("INSERT INTO notes(body) VALUES ('personal')")
        db.commit()
    before_sha = hashlib.sha256(unrelated.read_bytes()).hexdigest()
    bad_proc = subprocess.run(
        [
            sys.executable,
            str(HANDOFF_CLI),
            "expense-snapshot",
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
    assert bad_proc.returncode == 1
    assert hashlib.sha256(unrelated.read_bytes()).hexdigest() == before_sha
