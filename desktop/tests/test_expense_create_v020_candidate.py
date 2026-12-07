"""Unit tests for expense-create 0.2.0-candidate.1 contract bundle and reference executor."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from desktop.expense_create_v020_candidate import (
    CONTRACT_ID,
    CONTRACT_VERSION,
    CONTROL_PROFILE,
    DEFAULT_BUNDLE_DIR,
    LEGACY_CONTRACT_VERSION,
    QUERY_PROFILE,
    CreateV020Scope,
    append_desktop_revision,
    init_reference_source_db,
    lookup_create_receipt_v020,
    receive_expense_create_v020,
    resolve_requested_version,
    verify_bundle,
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
        self.assertGreaterEqual(summary["scenarios"], 12)
        self.assertGreaterEqual(summary["steps"], 50)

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
                initial_expenses=[],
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
            # Introduce a parent cycle: rev-001 -> rev-002 -> rev-001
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
            res = receive_expense_create_v020(
                db_path,
                _sample_command(expected_revision_id="rev-000"),
                scope=scope,
                version_headers=[CONTRACT_VERSION],
            )
            self.assertEqual(res["ok"], False)
            self.assertEqual(res["error"], "unprovable_ancestor")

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
