"""Unit tests for expense-create 0.2.0-candidate.1 contract bundle and reference executor."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, suppress
from pathlib import Path

from desktop.expense_create_v020_candidate import (
    CONTRACT_ID,
    CONTRACT_VERSION,
    CONTROL_PROFILE,
    DEFAULT_BUNDLE_DIR,
    LEGACY_CONTRACT_VERSION,
    QUERY_PROFILE,
    CreateV020Rejected,
    CreateV020Scope,
    append_desktop_revision,
    canonicalize_create_intent,
    init_reference_source_db,
    lookup_create_receipt_v020,
    receive_expense_create_v020,
    resolve_requested_version,
    verify_bundle,
)
from desktop.expense_executor import (
    Rejected as FormalV010Rejected,
)
from desktop.expense_executor import (
    canonicalize_intent as formal_v010_canonicalize,
)


def _sample_command(
    *,
    op_id: str = "op-unit-01",
    entity_id: str = "exp-unit-01",
    expected_revision_id: str = "rev-000",
    amount_cents: int = 3200,
) -> bytes:
    return json.dumps(
        {
            "profile": CONTROL_PROFILE,
            "kind": "expense.create",
            "operation": {
                "dataset_id": "ds-unit",
                "source_device_id": "dev-phone-1",
                "operation_id": op_id,
            },
            "target": {
                "travel_id": "trip-unit",
                "branch_id": "branch-main",
                "entity_id": entity_id,
            },
            "expected_revision_id": expected_revision_id,
            "payload": {
                "title": "单元测试消费",
                "amount_cents": amount_cents,
                "currency": "CNY",
                "paid_on": None,
                "category": "meal",
                "day": None,
                "activity_id": None,
                "notes": "",
                "receipt_ids": [],
                "allow_shared_receipts": False,
                "budget_item_id": None,
                "settles_budget": False,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _sample_lookup(op_id: str = "op-unit-01") -> bytes:
    return json.dumps(
        {
            "profile": QUERY_PROFILE,
            "kind": "receipt.lookup",
            "operation": {
                "dataset_id": "ds-unit",
                "source_device_id": "dev-phone-1",
                "operation_id": op_id,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


class TestExpenseCreateV020Candidate(unittest.TestCase):
    def test_verify_bundle_passes_all_scenarios(self) -> None:
        summary = verify_bundle(DEFAULT_BUNDLE_DIR)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["contract_id"], CONTRACT_ID)
        self.assertEqual(summary["contract_version"], CONTRACT_VERSION)
        self.assertGreaterEqual(summary["scenarios"], 15)
        self.assertGreaterEqual(summary["steps"], 70)

    def test_verify_bundle_rejects_tampered_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            copied = Path(td) / "bundle"
            shutil.copytree(DEFAULT_BUNDLE_DIR, copied)
            spec = copied / "SPEC.md"
            spec.write_text(spec.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "Digest mismatch"):
                verify_bundle(copied)

    def test_verify_bundle_rejects_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            copied = Path(td) / "bundle"
            shutil.copytree(DEFAULT_BUNDLE_DIR, copied)
            (copied / "result-mapping.json").unlink()
            with self.assertRaises(FileNotFoundError):
                verify_bundle(copied)

    def test_version_header_negotiation(self) -> None:
        self.assertEqual(resolve_requested_version(None), (LEGACY_CONTRACT_VERSION, None))
        self.assertEqual(resolve_requested_version([]), (LEGACY_CONTRACT_VERSION, None))
        self.assertEqual(resolve_requested_version(["0.1.0"]), (LEGACY_CONTRACT_VERSION, None))
        self.assertEqual(resolve_requested_version(["0.2.0-candidate.1"]), (CONTRACT_VERSION, None))
        for bad in ([""], ["   "], ["0.2.0"], ["9.9.9"], ["0.1.0", "0.2.0-candidate.1"]):
            ver, err = resolve_requested_version(bad)
            self.assertIsNone(ver)
            self.assertEqual(err, "unsupported_contract_version")

    def test_archived_trip_rejected_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "archived.sqlite"
            init_reference_source_db(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                initial_revision_id="rev-000",
                initial_itinerary={"day1_title": "归档行程"},
                initial_expenses=[],
                archived=True,
            )
            scope = CreateV020Scope(
                dataset_id="ds-unit",
                authorized_devices=frozenset({"dev-phone-1"}),
                authorized_targets=frozenset({("trip-unit", "branch-main")}),
            )
            res = receive_expense_create_v020(
                db_path,
                _sample_command(),
                scope=scope,
                version_headers=[CONTRACT_VERSION],
            )
            self.assertEqual(res["ok"], False)
            self.assertEqual(res["error"], "unauthorized")
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM exchange_receipts").fetchone()[0], 0
                )
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0], 1)

    def test_cyclic_parent_chain_fails_closed_as_unprovable_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "cycle.sqlite"
            init_reference_source_db(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                initial_revision_id="rev-000",
                initial_itinerary={"day1_title": "初始"},
                initial_expenses=[
                    {
                        "id": "exp-init",
                        "title": "初始消费",
                        "amount_cents": 1000,
                        "currency": "CNY",
                        "category": "meal",
                        "notes": "",
                    }
                ],
            )
            append_desktop_revision(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                new_revision_id="rev-001",
                trigger="desktop_edit",
                itinerary_patch={"day1_title": "改1"},
            )
            append_desktop_revision(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                new_revision_id="rev-002",
                trigger="desktop_edit",
                itinerary_patch={"day1_title": "改2"},
            )
            # Introduce a parent cycle: rev-001 <-> rev-002
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "UPDATE revisions SET parent_revision_id = 'rev-002' "
                    "WHERE revision_id = 'rev-001'"
                )
                conn.commit()
            scope = CreateV020Scope(
                dataset_id="ds-unit",
                authorized_devices=frozenset({"dev-phone-1"}),
                authorized_targets=frozenset({("trip-unit", "branch-main")}),
            )
            # Must reject regardless of whether baseline is inside the cycle (rev-001, rev-002)
            # or disconnected outside the cycle (rev-000).
            for idx, base_rev in enumerate(("rev-001", "rev-002", "rev-000"), start=1):
                res = receive_expense_create_v020(
                    db_path,
                    _sample_command(
                        op_id=f"op-cycle-{idx}",
                        entity_id=f"exp-cycle-{idx}",
                        expected_revision_id=base_rev,
                    ),
                    scope=scope,
                    version_headers=[CONTRACT_VERSION],
                )
                self.assertEqual(res["ok"], False, f"expected failure for baseline {base_rev}")
                self.assertEqual(res["error"], "unprovable_ancestor")

            with closing(sqlite3.connect(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                head = conn.execute(
                    "SELECT head_revision_id FROM branches WHERE branch_id = 'branch-main'"
                ).fetchone()["head_revision_id"]
                rev_cnt = conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
                rcpt_cnt = conn.execute("SELECT COUNT(*) FROM exchange_receipts").fetchone()[0]
                head_exps = json.loads(
                    conn.execute(
                        "SELECT expenses_json FROM revisions WHERE revision_id = ?",
                        (head,),
                    ).fetchone()["expenses_json"]
                )
            self.assertEqual(head, "rev-002")
            self.assertEqual(rev_cnt, 3)
            self.assertEqual(rcpt_cnt, 0)
            self.assertEqual([e["id"] for e in head_exps], ["exp-init"])

    def test_lookup_under_active_write_lock_returns_unknown_busy_then_settled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "busy.sqlite"
            init_reference_source_db(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                initial_revision_id="rev-000",
                initial_itinerary={"day1_title": "初始"},
                initial_expenses=[],
            )
            append_desktop_revision(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                new_revision_id="rev-001",
                trigger="desktop_edit",
                itinerary_patch={"day1_title": "桌面修改"},
            )
            scope = CreateV020Scope(
                dataset_id="ds-unit",
                authorized_devices=frozenset({"dev-phone-1"}),
                authorized_targets=frozenset({("trip-unit", "branch-main")}),
            )

            # 1. Active external BEGIN IMMEDIATE lock -> both legacy & candidate return storage_busy
            ext = sqlite3.connect(db_path, isolation_level=None)
            try:
                ext.execute("BEGIN IMMEDIATE")
                for headers in ([], [LEGACY_CONTRACT_VERSION], [CONTRACT_VERSION]):
                    res = lookup_create_receipt_v020(
                        db_path, _sample_lookup("op-ext-lock"), scope=scope, version_headers=headers
                    )
                    self.assertEqual(res["ok"], True)
                    self.assertEqual(res["state"], "unknown")
                    self.assertEqual(res["reason"], "storage_busy")
            finally:
                ext.execute("ROLLBACK")
                ext.close()

            # 2. In-flight write commits: busy during tx -> committed after commit
            locked = threading.Event()
            release = threading.Event()
            writer_res: dict = {}

            def _commit_writer() -> None:
                def _hook() -> None:
                    locked.set()
                    release.wait(timeout=10.0)

                writer_res["out"] = receive_expense_create_v020(
                    db_path,
                    _sample_command(op_id="op-lock-commit", entity_id="exp-lock-commit"),
                    scope=scope,
                    version_headers=[CONTRACT_VERSION],
                    result_revision_id="rev-002",
                    before_commit_hook=_hook,
                )

            t_commit = threading.Thread(target=_commit_writer)
            t_commit.start()
            self.assertTrue(locked.wait(timeout=10.0))
            try:
                for headers in ([], [LEGACY_CONTRACT_VERSION], [CONTRACT_VERSION]):
                    busy = lookup_create_receipt_v020(
                        db_path,
                        _sample_lookup("op-lock-commit"),
                        scope=scope,
                        version_headers=headers,
                    )
                    self.assertEqual(busy["state"], "unknown")
                    self.assertEqual(busy["reason"], "storage_busy")
            finally:
                release.set()
                t_commit.join(timeout=10.0)
            self.assertTrue(writer_res["out"]["ok"])

            after_commit_v2 = lookup_create_receipt_v020(
                db_path,
                _sample_lookup("op-lock-commit"),
                scope=scope,
                version_headers=[CONTRACT_VERSION],
            )
            self.assertEqual(after_commit_v2["state"], "committed")
            self.assertEqual(after_commit_v2["receipt"]["merge_mode"], "ancestor_append")
            self.assertEqual(after_commit_v2["receipt"]["result_revision_id"], "rev-002")

            after_commit_v1 = lookup_create_receipt_v020(
                db_path,
                _sample_lookup("op-lock-commit"),
                scope=scope,
                version_headers=[LEGACY_CONTRACT_VERSION],
            )
            self.assertEqual(after_commit_v1["state"], "committed")
            self.assertNotIn("merge_mode", after_commit_v1["receipt"])

            # 3. In-flight write rolls back: busy during tx -> not_found_at_settled_read after
            locked.clear()
            release.clear()

            def _rollback_writer() -> None:
                def _hook() -> None:
                    locked.set()
                    release.wait(timeout=10.0)
                    raise RuntimeError("simulated_crash_before_commit")

                with suppress(RuntimeError):
                    receive_expense_create_v020(
                        db_path,
                        _sample_command(op_id="op-lock-rb", entity_id="exp-lock-rb"),
                        scope=scope,
                        version_headers=[CONTRACT_VERSION],
                        result_revision_id="rev-003-rb",
                        before_commit_hook=_hook,
                    )

            t_rb = threading.Thread(target=_rollback_writer)
            t_rb.start()
            self.assertTrue(locked.wait(timeout=10.0))
            try:
                for headers in ([], [LEGACY_CONTRACT_VERSION], [CONTRACT_VERSION]):
                    busy = lookup_create_receipt_v020(
                        db_path, _sample_lookup("op-lock-rb"), scope=scope, version_headers=headers
                    )
                    self.assertEqual(busy["state"], "unknown")
                    self.assertEqual(busy["reason"], "storage_busy")
            finally:
                release.set()
                t_rb.join(timeout=10.0)

            for headers in ([LEGACY_CONTRACT_VERSION], [CONTRACT_VERSION]):
                settled = lookup_create_receipt_v020(
                    db_path, _sample_lookup("op-lock-rb"), scope=scope, version_headers=headers
                )
                self.assertEqual(settled["ok"], True)
                self.assertEqual(settled["state"], "not_found_at_settled_read")
                self.assertIsNone(settled["receipt"])

    def test_parser_and_digest_parity_against_formal_v010(self) -> None:
        # Verify every case in canonical-digests.json matches formal 0.1.0 byte-for-byte.
        digests = json.loads(
            (DEFAULT_BUNDLE_DIR / "canonical-digests.json").read_text(encoding="utf-8")
        )
        for case in digests["cases"]:
            raw = case["raw_json"].encode("utf-8")
            _, cand_bytes, cand_sha = canonicalize_create_intent(raw, case["channel"])
            _, form_bytes, form_sha = formal_v010_canonicalize(raw, case["channel"])
            self.assertEqual(cand_bytes, form_bytes, case["id"])
            self.assertEqual(cand_sha, form_sha, case["id"])

        # Positive boundaries: 129-char rev ID, 256-char rev ID, rev ID with spaces,
        # and >65536-byte raw payload with extra whitespace whose canonical form is ~592 bytes.
        rev_129 = "r" * 129
        rev_256 = "r" * 256
        compact_129 = _sample_command(expected_revision_id=rev_129)
        padded_70kb_cmd = (b" " * 70000) + compact_129 + (b"\n" * 64)
        padded_70kb_lookup = (b" " * 70000) + _sample_lookup("o" * 256) + (b"\n" * 64)
        self.assertGreater(len(padded_70kb_cmd), 65536)

        positive_cases = [
            ("control", compact_129),
            ("control", padded_70kb_cmd),
            ("control", _sample_command(expected_revision_id=rev_256)),
            ("control", _sample_command(expected_revision_id=" rev-with-space ")),
            ("receipt-query", _sample_lookup("o" * 256)),
            ("receipt-query", padded_70kb_lookup),
        ]
        for channel, raw in positive_cases:
            _, cand_bytes, cand_sha = canonicalize_create_intent(raw, channel)
            _, form_bytes, form_sha = formal_v010_canonicalize(raw, channel)
            self.assertEqual(cand_bytes, form_bytes)
            self.assertEqual(cand_sha, form_sha)

        # Compact and 70KB-whitespace-padded commands must produce the exact same operation digest.
        _, compact_bytes, compact_sha = canonicalize_create_intent(compact_129, "control")
        _, padded_bytes, padded_sha = canonicalize_create_intent(padded_70kb_cmd, "control")
        self.assertEqual(compact_bytes, padded_bytes)
        self.assertEqual(compact_sha, padded_sha)
        self.assertLess(len(padded_bytes), 1024)

        # Negative boundaries: must fail with the exact same error code as formal 0.1.0.
        base_doc = json.loads(_sample_command().decode("utf-8"))
        oversized_notes = dict(base_doc, payload=dict(base_doc["payload"], notes="x" * 66000))
        bad_profile = dict(base_doc, profile="wrong-profile")
        bad_kind = dict(base_doc, kind="expense.delete")
        negative_cases = [
            ("control", _sample_command(expected_revision_id="")),
            ("control", _sample_command(expected_revision_id="r" * 257)),
            ("control", _sample_command(expected_revision_id="中" * 342)),  # 1026 UTF-8 bytes
            ("control", json.dumps(oversized_notes).encode("utf-8")),
            ("control", json.dumps(bad_profile).encode("utf-8")),
            ("control", json.dumps(bad_kind).encode("utf-8")),
            ("control", b'{"a":1,"a":2}'),
            ("control", b"\xff\xfe"),
            ("receipt-query", _sample_lookup("")),
            ("receipt-query", _sample_lookup("o" * 257)),
            ("receipt-query", b'{"profile":"p1-host-query-1","kind":"wrong","operation":{}}'),
        ]
        for channel, raw in negative_cases:
            with self.assertRaises(CreateV020Rejected) as cand_ctx:
                canonicalize_create_intent(raw, channel)
            with self.assertRaises(FormalV010Rejected) as form_ctx:
                formal_v010_canonicalize(raw, channel)
            self.assertEqual(cand_ctx.exception.code, form_ctx.exception.code)

    def test_snapshot_permissions_remain_independent_and_receipt_shapes_by_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "perms.sqlite"
            init_reference_source_db(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                initial_revision_id="rev-000",
                initial_itinerary={"day1_title": "初始"},
                initial_expenses=[],
            )
            append_desktop_revision(
                db_path,
                dataset_id="ds-unit",
                travel_id="trip-unit",
                branch_id="branch-main",
                new_revision_id="rev-001",
                trigger="desktop_itinerary_edit",
                itinerary_patch={"day1_title": "桌面改过"},
            )
            scope = CreateV020Scope(
                dataset_id="ds-unit",
                authorized_devices=frozenset({"dev-phone-1"}),
                authorized_targets=frozenset({("trip-unit", "branch-main")}),
                can_write=True,
                can_lookup_receipt=True,
                can_read_expense_snapshot=False,
                can_read_itinerary_snapshot=False,
            )
            res = receive_expense_create_v020(
                db_path,
                _sample_command(expected_revision_id="rev-000"),
                scope=scope,
                version_headers=[CONTRACT_VERSION],
                result_revision_id="rev-002",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["receipt"]["merge_mode"], "ancestor_append")
            self.assertEqual(res["receipt"]["base_revision_id"], "rev-000")
            self.assertEqual(res["receipt"]["applied_onto_revision_id"], "rev-001")
            self.assertEqual(res["receipt"]["result_revision_id"], "rev-002")

            # 0.2.0-candidate.1 lookup returns 3-revision fields; 0.1.0 retains legacy shape.
            v2_lookup = lookup_create_receipt_v020(
                db_path, _sample_lookup(), scope=scope, version_headers=[CONTRACT_VERSION]
            )
            self.assertEqual(v2_lookup["receipt"]["merge_mode"], "ancestor_append")
            v1_lookup = lookup_create_receipt_v020(
                db_path, _sample_lookup(), scope=scope, version_headers=[LEGACY_CONTRACT_VERSION]
            )
            self.assertNotIn("merge_mode", v1_lookup["receipt"])
            self.assertNotIn("base_revision_id", v1_lookup["receipt"])
            self.assertEqual(v1_lookup["receipt"]["result_revision_id"], "rev-002")


if __name__ == "__main__":
    unittest.main()
