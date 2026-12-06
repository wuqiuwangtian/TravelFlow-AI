"""Unit tests for persistent sync dataset identity and D1 restored-copy distinction."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend.scripts.handoff_database import (
    HANDOFF_APPLICATION_ID,
    HANDOFF_FORMAT,
    validate_handoff_database,
)
from desktop import backup as d1_backup
from desktop import runtime as desktop_runtime
from desktop.sync_database import (
    enable_source_sync,
    inspect_sync_database,
    list_sync_targets,
    pre_enable_backup_record_path,
    pre_enable_backups_root,
    sync_identity_sidecar_path,
    validate_sync_database,
    validate_sync_target,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "d1"


def _unpack_normal_app_fixture(dest_db: Path) -> dict:
    raw = gzip.decompress((FIXTURE_DIR / "fictional-trip.sqlite.gz").read_bytes())
    expected = json.loads((FIXTURE_DIR / "expected.json").read_text(encoding="utf-8"))
    if hashlib.sha256(raw).hexdigest() != expected["database_sha256"]:
        raise AssertionError("D1 fixture checksum mismatch")
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    dest_db.write_bytes(raw)
    # Ensure exchange tables exist just like current create_connection() creates on normal-app DBs.
    with closing(sqlite3.connect(dest_db)) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS exchange_operation_receipts (
                dataset_id TEXT NOT NULL,
                source_device_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                canonical_profile TEXT NOT NULL,
                intent_sha256 TEXT NOT NULL,
                canonical_intent_json TEXT NOT NULL,
                effect TEXT NOT NULL,
                result_version_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                origin_direction TEXT NOT NULL DEFAULT 'received',
                committed_at TEXT NOT NULL,
                PRIMARY KEY (dataset_id, source_device_id, operation_id)
            );
            CREATE TABLE IF NOT EXISTS exchange_outbound_operations (
                dataset_id TEXT NOT NULL,
                source_device_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                canonical_profile TEXT NOT NULL,
                intent_sha256 TEXT NOT NULL,
                canonical_intent_json TEXT NOT NULL,
                raw_command_json TEXT NOT NULL,
                expected_revision_id TEXT NOT NULL,
                source_revision_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL DEFAULT 'unsent',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (dataset_id, source_device_id, operation_id)
            );
            """
        )
        db.commit()
    return expected


class SyncDatabaseIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="sync-id-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source_db = self.root / "source" / "travel.sqlite"
        self.expected = _unpack_normal_app_fixture(self.source_db)

    def test_unenabled_enable_reopen_and_d1_restored_copy_distinction(self) -> None:
        # 1. Unenabled normal-app DB fails closed under both default and source modes.
        before = inspect_sync_database(self.source_db)
        self.assertEqual(before["status"], "unenabled")
        self.assertFalse(before["enabled"])
        self.assertIsNone(before["dataset_id"])
        with self.assertRaisesRegex(ValueError, "invalid_handoff_database"):
            validate_sync_database(self.source_db, allow_source=False)
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(self.source_db, allow_source=True)

        # 2. Explicit enable creates a persistent dataset_id and leaves PRAGMA application_id == 0.
        enabled = enable_source_sync(self.source_db)
        self.assertEqual(enabled["status"], "enabled")
        self.assertEqual(enabled["kind"], "source")
        self.assertTrue(enabled["created"])
        self.assertFalse(enabled["reused"])
        ds_source = enabled["dataset_id"]
        self.assertTrue(ds_source.startswith("ds-"))
        self.assertTrue(sync_identity_sidecar_path(self.source_db).is_file())

        # Isolated handoff gate MUST still reject the enabled normal-app source DB!
        with self.assertRaisesRegex(ValueError, "invalid_handoff_database"):
            validate_handoff_database(self.source_db)
        with self.assertRaisesRegex(ValueError, "invalid_handoff_database"):
            validate_sync_database(self.source_db, allow_source=False)

        # 3. Repeat enablement and reopen preserve the exact same dataset_id.
        re_enabled = enable_source_sync(self.source_db)
        self.assertFalse(re_enabled["created"])
        self.assertTrue(re_enabled["reused"])
        self.assertEqual(re_enabled["dataset_id"], ds_source)

        validated = validate_sync_database(self.source_db, allow_source=True)
        self.assertEqual(validated.kind, "source")
        self.assertEqual(validated.dataset_id, ds_source)

        # 4. D1 backup + restore copy is distinguished from original and rejected before enable.
        backup_pkg = self.root / "backup-pkg"
        d1_backup.create_backup(self.source_db, backup_pkg)
        # Snapshot inside backup package is rejected.
        with self.assertRaisesRegex(ValueError, "invalid_sync_database"):
            validate_sync_database(backup_pkg / "snapshot.sqlite", allow_source=True)

        restored_dir = self.root / "restored-copy"
        restored = d1_backup.restore_backup(backup_pkg, restored_dir)
        copy_db = Path(restored["path"])

        copy_info = inspect_sync_database(copy_db)
        self.assertEqual(copy_info["status"], "restored_copy")
        self.assertFalse(copy_info["enabled"])
        self.assertIsNone(copy_info["dataset_id"])
        self.assertEqual(copy_info["copied_from_dataset_id"], ds_source)
        self.assertEqual(copy_info["copied_from_database"], str(self.source_db.resolve()))

        with self.assertRaisesRegex(ValueError, "sync_restored_copy_not_enabled"):
            validate_sync_database(copy_db, allow_source=True)

        # Even manually copying the sidecar next to copy_db still detects restored_copy!
        shutil.copy2(
            sync_identity_sidecar_path(self.source_db),
            sync_identity_sidecar_path(copy_db),
        )
        self.assertEqual(inspect_sync_database(copy_db)["status"], "restored_copy")
        with self.assertRaisesRegex(ValueError, "sync_restored_copy_not_enabled"):
            validate_sync_database(copy_db, allow_source=True)
        sync_identity_sidecar_path(copy_db).unlink()

        # Default enable on restored copy requires explicit confirmation.
        with self.assertRaisesRegex(ValueError, "sync_restored_copy_requires_explicit_confirm"):
            enable_source_sync(copy_db)

        # Explicit enable on restored copy mints a distinct dataset_id and preserves lineage.
        copy_enabled = enable_source_sync(copy_db, allow_restored_copy=True)
        self.assertEqual(copy_enabled["status"], "enabled")
        self.assertEqual(copy_enabled["kind"], "restored_copy")
        self.assertTrue(copy_enabled["created"])
        ds_copy = copy_enabled["dataset_id"]
        self.assertNotEqual(ds_copy, ds_source)
        self.assertEqual(copy_enabled["copied_from_dataset_id"], ds_source)

        # Repeat enable on already-enabled restored copy preserves ds_copy.
        copy_repeat = enable_source_sync(copy_db)
        self.assertTrue(copy_repeat["reused"])
        self.assertEqual(copy_repeat["dataset_id"], ds_copy)

        # Original source DB identity stays unchanged.
        self.assertEqual(
            validate_sync_database(self.source_db, allow_source=True).dataset_id, ds_source
        )

    def test_sidecar_tampering_and_missing_sidecar_fail_closed(self) -> None:
        enabled = enable_source_sync(self.source_db)
        sidecar = sync_identity_sidecar_path(self.source_db)

        # Tampered token fails closed.
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        data["instance_binding_token"] = "0" * 64
        sidecar.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "identity_mismatch")
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            validate_sync_database(self.source_db, allow_source=True)
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            enable_source_sync(self.source_db)

        # Missing sidecar at original path fails closed.
        sidecar.unlink()
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "identity_mismatch")
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            validate_sync_database(self.source_db, allow_source=True)
        self.assertEqual(
            inspect_sync_database(self.source_db)["copied_from_database"],
            str(self.source_db.resolve()),
        )
        self.assertIsNotNone(enabled["dataset_id"])

    def test_reuses_runtime_database_owner_check(self) -> None:
        # Matching `application` owner allows enable + validate.
        app_selection = {
            "profile": "application",
            "mode": desktop_runtime.mode(),
            "project": str(REPO_ROOT),
            "backend_cwd": str(REPO_ROOT / "backend"),
            "database": str(self.source_db.resolve()),
        }
        with desktop_runtime.database_lock(app_selection):
            pass
        enabled = enable_source_sync(self.source_db)
        self.assertEqual(enabled["status"], "enabled")

        # Foreign mode or `application-qa` owner blocks both inspect/validate and enable.
        owner_file = self.source_db.with_name(self.source_db.name + ".travelflow-owner.json")
        owner_file.write_text(
            json.dumps({**app_selection, "profile": "application-qa"}),
            encoding="utf-8",
        )
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "owner_mismatch")
        with self.assertRaisesRegex(ValueError, "sync_owner_mismatch"):
            validate_sync_database(self.source_db, allow_source=True)
        with self.assertRaisesRegex(ValueError, "sync_owner_mismatch"):
            enable_source_sync(self.source_db)

    def test_handoff_database_preserved_and_target_validation(self) -> None:
        # Stamp a separate isolated handoff DB and verify handoff path stays intact.
        handoff_db = self.root / "handoff" / "travel.sqlite"
        _unpack_normal_app_fixture(handoff_db)
        digest = hashlib.sha256(handoff_db.read_bytes()).hexdigest()
        with closing(sqlite3.connect(handoff_db, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(f"PRAGMA application_id = {HANDOFF_APPLICATION_ID}")
            db.execute(
                "CREATE TABLE handoff_trip_meta ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "handoff_format TEXT NOT NULL, "
                "fixture_database_sha256 TEXT NOT NULL, "
                "dataset_id TEXT NOT NULL, "
                "travel_id TEXT NOT NULL, "
                "branch_id TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO handoff_trip_meta VALUES "
                "(1, ?, ?, 'handoff-ds-1', ?, ?, '2026-12-06T00:00:00Z')",
                (HANDOFF_FORMAT, digest, self.expected["session"], self.expected["main_branch"]),
            )
            db.execute("PRAGMA wal_checkpoint(FULL)")

        h_id = validate_sync_database(handoff_db, allow_source=False)
        self.assertEqual(h_id.kind, "handoff")
        self.assertEqual(h_id.dataset_id, "handoff-ds-1")
        with self.assertRaisesRegex(ValueError, "cannot_enable_handoff_as_source"):
            enable_source_sync(handoff_db)

        # Target listing & branch validation on enabled normal-app source DB.
        enable_source_sync(self.source_db)
        targets = list_sync_targets(self.source_db, allow_source=True)
        self.assertEqual(len(targets["trips"]), 1)
        branch_ids = {b["branch_id"] for b in targets["trips"][0]["branches"]}
        self.assertEqual(branch_ids, {self.expected["main_branch"], self.expected["fork_branch"]})

        chosen = validate_sync_target(
            self.source_db,
            travel_id=self.expected["session"],
            branch_id=self.expected["fork_branch"],
            allow_source=True,
        )
        self.assertEqual(chosen["branch_id"], self.expected["fork_branch"])

        with self.assertRaisesRegex(ValueError, "sync_target_unavailable"):
            validate_sync_target(
                self.source_db,
                travel_id=self.expected["session"],
                branch_id="nonexistent-branch",
                allow_source=True,
            )

        # Archiving the trip makes the target unavailable.
        with closing(sqlite3.connect(self.source_db)) as db:
            db.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (self.expected["session"],))
            db.commit()
        with self.assertRaisesRegex(ValueError, "sync_target_unavailable"):
            validate_sync_target(
                self.source_db,
                travel_id=self.expected["session"],
                branch_id=self.expected["main_branch"],
                allow_source=True,
            )

    def test_internal_cli_inspect_enable_and_targets(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        p1 = subprocess.run(
            [
                sys.executable,
                "-m",
                "desktop.sync_database",
                "inspect",
                "--database",
                str(self.source_db),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(p1.stdout)["status"], "unenabled")

        p2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "desktop.sync_database",
                "enable",
                "--database",
                str(self.source_db),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        ds_id = json.loads(p2.stdout)["dataset_id"]

        p3 = subprocess.run(
            [
                sys.executable,
                "-m",
                "desktop.sync_database",
                "targets",
                "--database",
                str(self.source_db),
                "--allow-source",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(p3.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["dataset_id"], ds_id)
        self.assertEqual(len(out["trips"]), 1)

    def test_first_enable_write_failures_allow_safe_retry_but_post_active_loss_fails_closed(
        self,
    ) -> None:
        # 1. Simulated os.replace failure after Phase 1 `pending` commit.
        with (
            patch("desktop.sync_database.os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            enable_source_sync(self.source_db)

        sidecar = sync_identity_sidecar_path(self.source_db)
        self.assertFalse(sidecar.exists())
        incomplete = inspect_sync_database(self.source_db)
        self.assertEqual(incomplete["status"], "enable_incomplete")
        self.assertFalse(incomplete["enabled"])
        pending_ds = incomplete["pending_dataset_id"]
        self.assertTrue(isinstance(pending_ds, str) and pending_ds.startswith("ds-"))
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(self.source_db, allow_source=True)

        # 2. Retry after transient failure succeeds and preserves the pending dataset_id.
        retried = enable_source_sync(self.source_db)
        self.assertEqual(retried["status"], "enabled")
        self.assertEqual(retried["dataset_id"], pending_ds)
        self.assertTrue(sidecar.is_file())
        self.assertEqual(
            validate_sync_database(self.source_db, allow_source=True).dataset_id, pending_ds
        )

        # 3. Once activation succeeded (`active`), losing the sidecar MUST reject access and retry!
        sidecar.unlink()
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "identity_mismatch")
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            validate_sync_database(self.source_db, allow_source=True)
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            enable_source_sync(self.source_db)

        # 4. Also verify a second DB failing inside _stage_sidecar_file retries cleanly.
        db2 = self.root / "source-stage-fail" / "travel.sqlite"
        _unpack_normal_app_fixture(db2)
        with (
            patch("desktop.sync_database._stage_sidecar_file", side_effect=OSError("write err")),
            self.assertRaises(OSError),
        ):
            enable_source_sync(db2)
        self.assertEqual(inspect_sync_database(db2)["status"], "enable_incomplete")
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(db2, allow_source=True)
        recovered = enable_source_sync(db2)
        self.assertEqual(recovered["status"], "enabled")
        self.assertEqual(
            validate_sync_database(db2, allow_source=True).dataset_id, recovered["dataset_id"]
        )

    def test_first_enable_process_exit_before_sidecar_and_before_active_recovers_cleanly(
        self,
    ) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}

        # Case A: Subprocess exits abruptly right BEFORE os.replace (after Phase 1 `pending`).
        db_a = self.root / "crash-before-replace" / "travel.sqlite"
        _unpack_normal_app_fixture(db_a)
        crash_a = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "import desktop.sync_database as sd\n"
            "def boom(src, dst):\n"
            "    os._exit(77)\n"
            "with patch.object(sd.os, 'replace', side_effect=boom):\n"
            "    sd.enable_source_sync(Path(sys.argv[1]))\n"
        )
        proc_a = subprocess.run(
            [sys.executable, "-c", crash_a, str(db_a)],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )
        self.assertEqual(proc_a.returncode, 77)
        info_a = inspect_sync_database(db_a)
        self.assertEqual(info_a["status"], "enable_incomplete")
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(db_a, allow_source=True)
        done_a = enable_source_sync(db_a)
        self.assertEqual(done_a["status"], "enabled")
        self.assertEqual(done_a["dataset_id"], info_a["pending_dataset_id"])

        # Case B: Subprocess exits abruptly AFTER sidecar os.replace, BEFORE Phase 3 `active`.
        db_b = self.root / "crash-before-active" / "travel.sqlite"
        _unpack_normal_app_fixture(db_b)
        crash_b = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "import desktop.sync_database as sd\n"
            "orig_replace = os.replace\n"
            "def replace_then_exit(src, dst):\n"
            "    orig_replace(src, dst)\n"
            "    os._exit(78)\n"
            "with patch.object(sd.os, 'replace', side_effect=replace_then_exit):\n"
            "    sd.enable_source_sync(Path(sys.argv[1]))\n"
        )
        proc_b = subprocess.run(
            [sys.executable, "-c", crash_b, str(db_b)],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )
        self.assertEqual(proc_b.returncode, 78)
        self.assertTrue(sync_identity_sidecar_path(db_b).is_file())
        sidecar_ds = json.loads(sync_identity_sidecar_path(db_b).read_text(encoding="utf-8"))[
            "dataset_id"
        ]
        self.assertEqual(inspect_sync_database(db_b)["status"], "enable_incomplete")
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(db_b, allow_source=True)
        done_b = enable_source_sync(db_b)
        self.assertEqual(done_b["status"], "enabled")
        self.assertEqual(done_b["dataset_id"], sidecar_ds)

        # Once active, deleting the sidecar MUST fail closed!
        sync_identity_sidecar_path(db_b).unlink()
        with self.assertRaisesRegex(ValueError, "sync_identity_mismatch"):
            validate_sync_database(db_b, allow_source=True)

    def test_restored_copy_failed_enable_retries_only_with_explicit_confirm(self) -> None:
        src = enable_source_sync(self.source_db)
        pkg = self.root / "backup-copy-retry"
        d1_backup.create_backup(self.source_db, pkg)
        copy_db = Path(d1_backup.restore_backup(pkg, self.root / "copy-retry")["path"])

        with (
            patch("desktop.sync_database.os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            enable_source_sync(copy_db, allow_restored_copy=True)

        self.assertEqual(inspect_sync_database(copy_db)["status"], "enable_incomplete")
        with self.assertRaisesRegex(ValueError, "sync_restored_copy_not_enabled"):
            validate_sync_database(copy_db, allow_source=True)
        with self.assertRaisesRegex(ValueError, "sync_restored_copy_requires_explicit_confirm"):
            enable_source_sync(copy_db, allow_restored_copy=False)

        recovered = enable_source_sync(copy_db, allow_restored_copy=True)
        self.assertEqual(recovered["status"], "enabled")
        self.assertEqual(recovered["kind"], "restored_copy")
        self.assertNotEqual(recovered["dataset_id"], src["dataset_id"])
        self.assertEqual(recovered["copied_from_dataset_id"], src["dataset_id"])

    def test_concurrent_enable_and_concurrent_retry_converge_to_single_identity(self) -> None:
        # 1. Six concurrent threads enabling a fresh DB simultaneously.
        fresh_db = self.root / "concurrent-threads" / "travel.sqlite"
        _unpack_normal_app_fixture(fresh_db)
        barrier = threading.Barrier(6)

        def _worker() -> dict:
            barrier.wait(timeout=10.0)
            return enable_source_sync(fresh_db)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: _worker(), range(6)))

        dataset_ids = {r["dataset_id"] for r in results}
        self.assertEqual(len(dataset_ids), 1)
        self.assertEqual(sum(1 for r in results if r["created"]), 1)
        self.assertEqual(sum(1 for r in results if r["reused"]), 5)

        # 2. Four concurrent OS subprocesses retrying simultaneously right after a failed enable!
        retry_db = self.root / "concurrent-procs" / "travel.sqlite"
        _unpack_normal_app_fixture(retry_db)
        with (
            patch("desktop.sync_database.os.replace", side_effect=OSError("simulated failure")),
            self.assertRaises(OSError),
        ):
            enable_source_sync(retry_db)
        pending_ds = inspect_sync_database(retry_db)["pending_dataset_id"]

        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "desktop.sync_database",
                    "enable",
                    "--database",
                    str(retry_db),
                ],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(4)
        ]
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=20.0)
            self.assertEqual(proc.returncode, 0, f"stderr={err!r} stdout={out!r}")
            parsed = json.loads(out)
            self.assertTrue(parsed["ok"])
            outputs.append(parsed["dataset_id"])

        self.assertEqual(set(outputs), {pending_ds})
        self.assertEqual(validate_sync_database(retry_db, allow_source=True).dataset_id, pending_ds)

    def test_pre_enable_backup_created_verified_and_preserved_on_repeat_and_concurrent(
        self,
    ) -> None:
        # 1. Explicit backup_dir on first enable creates & verifies D1 backup before mutating DB.
        explicit_backup = self.root / "explicit-pre-backup"
        enabled = enable_source_sync(self.source_db, backup_dir=explicit_backup)
        self.assertEqual(enabled["status"], "enabled")
        b_info = enabled["pre_enable_backup"]
        self.assertIsNotNone(b_info)
        self.assertEqual(Path(b_info["path"]), explicit_backup.resolve())
        self.assertTrue(b_info["created"])
        self.assertFalse(b_info["reused"])

        verified = d1_backup.verify_backup(explicit_backup)
        self.assertEqual(verified["sha256"], b_info["sha256"])
        snap_before = (explicit_backup / d1_backup.SNAPSHOT).read_bytes()
        manifest_before = (explicit_backup / d1_backup.MANIFEST).read_bytes()

        # Backup snapshot was taken BEFORE sync_dataset_identity was written to source_db!
        with closing(sqlite3.connect(explicit_backup / d1_backup.SNAPSHOT)) as bdb:
            btables = {
                r[0] for r in bdb.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
        self.assertNotIn("sync_dataset_identity", btables)

        # inspect_sync_database and validate_sync_database both expose the backup location.
        insp = inspect_sync_database(self.source_db)
        self.assertEqual(insp["pre_enable_backup"]["path"], str(explicit_backup.resolve()))
        self.assertEqual(insp["pre_enable_backup"]["sha256"], b_info["sha256"])
        val = validate_sync_database(self.source_db, allow_source=True)
        self.assertEqual(val.pre_enable_backup_path, str(explicit_backup.resolve()))
        self.assertEqual(val.pre_enable_backup_sha256, b_info["sha256"])

        # 2. Repeat enable (even with another backup_dir) keeps identity & backup untouched.
        unused_dir = self.root / "must-not-be-created"
        again = enable_source_sync(self.source_db, backup_dir=unused_dir)
        self.assertTrue(again["reused"])
        self.assertEqual(again["dataset_id"], enabled["dataset_id"])
        self.assertEqual(again["pre_enable_backup"]["path"], str(explicit_backup.resolve()))
        self.assertTrue(again["pre_enable_backup"]["reused"])
        self.assertFalse(unused_dir.exists())
        self.assertEqual((explicit_backup / d1_backup.SNAPSHOT).read_bytes(), snap_before)
        self.assertEqual((explicit_backup / d1_backup.MANIFEST).read_bytes(), manifest_before)

        # 3. Concurrent first enable creates EXACTLY ONE backup package and one dataset_id.
        conc_db = self.root / "conc-backup" / "travel.sqlite"
        _unpack_normal_app_fixture(conc_db)
        barrier = threading.Barrier(6)

        def _worker() -> dict:
            barrier.wait(timeout=10.0)
            return enable_source_sync(conc_db)

        with ThreadPoolExecutor(max_workers=6) as pool:
            res = list(pool.map(lambda _: _worker(), range(6)))

        self.assertEqual(len({r["dataset_id"] for r in res}), 1)
        backup_paths = {r["pre_enable_backup"]["path"] for r in res}
        self.assertEqual(len(backup_paths), 1)
        backup_pkgs = list(pre_enable_backups_root(conc_db).iterdir())
        self.assertEqual(len(backup_pkgs), 1)

    def test_pre_enable_backup_failure_keeps_unenabled_and_rejects_incomplete_backup(self) -> None:
        # 1. Backup creation error keeps DB strictly unenabled (no identity table, no sidecar).
        with (
            patch(
                "desktop.sync_database.d1_backup.create_backup",
                side_effect=OSError("simulated disk full"),
            ),
            self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_failed"),
        ):
            enable_source_sync(self.source_db)

        self.assertEqual(inspect_sync_database(self.source_db)["status"], "unenabled")
        self.assertFalse(sync_identity_sidecar_path(self.source_db).exists())
        self.assertFalse(pre_enable_backup_record_path(self.source_db).exists())
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(self.source_db, allow_source=True)
        with closing(sqlite3.connect(self.source_db)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        self.assertNotIn("sync_dataset_identity", tables)

        # 2. Backup verification failure also keeps DB strictly unenabled.
        with (
            patch(
                "desktop.sync_database.d1_backup.verify_backup",
                side_effect=ValueError("simulated corrupt snapshot"),
            ),
            self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_failed"),
        ):
            enable_source_sync(self.source_db, backup_dir=self.root / "verify-fail-pkg")
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "unenabled")
        with self.assertRaisesRegex(ValueError, "sync_not_enabled"):
            validate_sync_database(self.source_db, allow_source=True)

        # 3. Pre-existing incomplete backup directory (e.g. .partial left from a killed copy)
        #    is NEVER treated as success and NEVER overwritten!
        incomplete_dir = self.root / "incomplete-backup"
        incomplete_dir.mkdir()
        partial_marker = incomplete_dir / ".partial"
        partial_marker.write_bytes(b"truncated-sqlite")
        with self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_failed"):
            enable_source_sync(self.source_db, backup_dir=incomplete_dir)
        self.assertEqual(partial_marker.read_bytes(), b"truncated-sqlite")
        self.assertEqual(inspect_sync_database(self.source_db)["status"], "unenabled")

        # 4. Subsequent clean enable into a fresh directory succeeds cleanly.
        clean_dir = self.root / "clean-backup"
        ok = enable_source_sync(self.source_db, backup_dir=clean_dir)
        self.assertEqual(ok["status"], "enabled")
        self.assertEqual(Path(ok["pre_enable_backup"]["path"]), clean_dir.resolve())

    def test_interrupted_enable_after_backup_reuses_backup_and_rejects_tampered_backup(
        self,
    ) -> None:
        # Case A: Process exits AFTER backup succeeded & pointer written, BEFORE Phase 1 SQLite!
        db_a = self.root / "interrupt-after-backup" / "travel.sqlite"
        _unpack_normal_app_fixture(db_a)
        explicit_a = self.root / "backup-after-crash"
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        crash_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "import desktop.sync_database as sd\n"
            "orig_write = sd._write_pre_enable_backup_record\n"
            "def write_then_exit(path, value):\n"
            "    orig_write(path, value)\n"
            "    os._exit(85)\n"
            "with patch.object(\n"
            "    sd, '_write_pre_enable_backup_record', side_effect=write_then_exit\n"
            "):\n"
            "    sd.enable_source_sync(Path(sys.argv[1]), backup_dir=Path(sys.argv[2]))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", crash_script, str(db_a), str(explicit_a)],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 85)
        self.assertEqual(inspect_sync_database(db_a)["status"], "unenabled")
        snap_bytes = (explicit_a / d1_backup.SNAPSHOT).read_bytes()

        # Retry reuses the already-verified backup without overwriting it!
        retried_a = enable_source_sync(db_a, backup_dir=explicit_a)
        self.assertEqual(retried_a["status"], "enabled")
        self.assertTrue(retried_a["pre_enable_backup"]["reused"])
        self.assertFalse(retried_a["pre_enable_backup"]["created"])
        self.assertEqual(Path(retried_a["pre_enable_backup"]["path"]), explicit_a.resolve())
        self.assertEqual((explicit_a / d1_backup.SNAPSHOT).read_bytes(), snap_bytes)

        # Case B: Phase 2 sidecar failure -> retry reuses backup; if backup is tampered while
        #         DB is already `pending`, retry MUST fail closed (never treat tampered as valid!).
        db_b = self.root / "interrupt-phase2" / "travel.sqlite"
        _unpack_normal_app_fixture(db_b)
        explicit_b = self.root / "backup-phase2"
        with (
            patch("desktop.sync_database.os.replace", side_effect=OSError("sidecar fail")),
            self.assertRaises(OSError),
        ):
            enable_source_sync(db_b, backup_dir=explicit_b)
        self.assertEqual(inspect_sync_database(db_b)["status"], "enable_incomplete")

        # Tamper with manifest -> retry MUST reject with sync_pre_enable_backup_invalid!
        manifest_b = explicit_b / d1_backup.MANIFEST
        saved_manifest_b = manifest_b.read_bytes()
        manifest_b.unlink()
        with self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_invalid"):
            enable_source_sync(db_b, backup_dir=explicit_b)
        self.assertEqual(inspect_sync_database(db_b)["status"], "enable_incomplete")

        # Restore intact manifest -> retry reuses verified backup and completes cleanly!
        manifest_b.write_bytes(saved_manifest_b)
        done_b = enable_source_sync(db_b, backup_dir=explicit_b)
        self.assertEqual(done_b["status"], "enabled")
        self.assertTrue(done_b["pre_enable_backup"]["reused"])
        self.assertEqual(Path(done_b["pre_enable_backup"]["path"]), explicit_b.resolve())

    def test_retry_backup_freshness_unchanged_edited_and_swapped_db(self) -> None:
        """Retry reuses backup only when committed content matches; edited/swapped mints new."""
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        crash_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "import desktop.sync_database as sd\n"
            "orig_write = sd._write_pre_enable_backup_record\n"
            "def write_then_exit(path, value):\n"
            "    orig_write(path, value)\n"
            "    os._exit(85)\n"
            "with patch.object(\n"
            "    sd, '_write_pre_enable_backup_record', side_effect=write_then_exit\n"
            "):\n"
            "    sd.enable_source_sync(Path(sys.argv[1]))\n"
        )

        def _interrupt_after_backup(db_path: Path) -> Path:
            proc = subprocess.run(
                [sys.executable, "-c", crash_script, str(db_path)],
                cwd=REPO_ROOT,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 85)
            self.assertEqual(inspect_sync_database(db_path)["status"], "unenabled")
            rec = json.loads(pre_enable_backup_record_path(db_path).read_text(encoding="utf-8"))
            return Path(rec["backup_path"])

        def _read_session_and_amount(db_path: Path) -> tuple[str, str, int]:
            with closing(sqlite3.connect(db_path)) as db:
                sid, title = db.execute("SELECT id, title FROM sessions LIMIT 1").fetchone()
                itinerary = json.loads(
                    db.execute(
                        "SELECT p.itinerary FROM versions v JOIN plans p ON p.version_id = v.id "
                        "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                        (db.execute("SELECT id FROM branches WHERE is_primary = 1").fetchone()[0],),
                    ).fetchone()[0]
                )
                total = sum(int(e["amount_cents"]) for e in (itinerary.get("expenses") or []))
                return str(sid), str(title), total

        # 1. Unchanged DB: retry reuses existing backup (no second backup created).
        db_same = self.root / "fresh-same" / "travel.sqlite"
        _unpack_normal_app_fixture(db_same)
        b_same = _interrupt_after_backup(db_same)
        snap_same = (b_same / d1_backup.SNAPSHOT).read_bytes()
        res_same = enable_source_sync(db_same)
        self.assertTrue(res_same["pre_enable_backup"]["reused"])
        self.assertEqual(Path(res_same["pre_enable_backup"]["path"]), b_same)
        self.assertEqual(len(list(pre_enable_backups_root(db_same).iterdir())), 1)
        self.assertEqual((b_same / d1_backup.SNAPSHOT).read_bytes(), snap_same)

        # 2. Edited DB (committed WAL edit): preserves old backup and creates a verified new one.
        db_edit = self.root / "fresh-edit" / "travel.sqlite"
        _unpack_normal_app_fixture(db_edit)
        b_edit_old = _interrupt_after_backup(db_edit)
        snap_edit_old = (b_edit_old / d1_backup.SNAPSHOT).read_bytes()
        with closing(sqlite3.connect(db_edit)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            head_vid = db.execute(
                "SELECT id FROM versions WHERE branch_id = ? ORDER BY seq DESC LIMIT 1",
                (self.expected["main_branch"],),
            ).fetchone()[0]
            itin = json.loads(
                db.execute(
                    "SELECT itinerary FROM plans WHERE version_id = ?", (head_vid,)
                ).fetchone()[0]
            )
            itin["expenses"].append(
                {
                    "id": "added-before-retry",
                    "title": "重试前新增消费",
                    "amount_cents": 3500,
                    "category": "ticket",
                }
            )
            db.execute(
                "UPDATE plans SET itinerary = ? WHERE version_id = ?",
                (json.dumps(itin, ensure_ascii=False), head_vid),
            )
            db.commit()

        # Refuses reusing stale backup_dir explicitly and stays unenabled.
        with self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_failed"):
            enable_source_sync(db_edit, backup_dir=b_edit_old)
        self.assertEqual(inspect_sync_database(db_edit)["status"], "unenabled")

        res_edit = enable_source_sync(db_edit)
        b_edit_new = Path(res_edit["pre_enable_backup"]["path"])
        self.assertTrue(res_edit["pre_enable_backup"]["created"])
        self.assertNotEqual(b_edit_new, b_edit_old)
        self.assertEqual((b_edit_old / d1_backup.SNAPSHOT).read_bytes(), snap_edit_old)

        rest_old = Path(d1_backup.restore_backup(b_edit_old, self.root / "rest-edit-old")["path"])
        rest_new = Path(d1_backup.restore_backup(b_edit_new, self.root / "rest-edit-new")["path"])
        self.assertEqual(_read_session_and_amount(rest_old)[2], 8635)
        self.assertEqual(_read_session_and_amount(rest_new)[2], 8635 + 3500)

        # 3. Swapped DB at exact same path: preserves old backup and creates a new backup for DB B.
        db_swap = self.root / "fresh-swap" / "travel.sqlite"
        _unpack_normal_app_fixture(db_swap)
        b_swap_old = _interrupt_after_backup(db_swap)
        snap_swap_old = (b_swap_old / d1_backup.SNAPSHOT).read_bytes()

        db_other = self.root / "swap-source-b" / "travel.sqlite"
        _unpack_normal_app_fixture(db_other)
        with closing(sqlite3.connect(db_other)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE sessions SET id = 'trip-swapped-b', title = '虚构成都两日游'")
            db.execute("UPDATE branches SET session_id = 'trip-swapped-b'")
            db.execute("UPDATE receipt_assets SET session_id = 'trip-swapped-b'")
            db.execute("UPDATE photo_assets SET session_id = 'trip-swapped-b'")
            db.commit()
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        for suffix in ("-wal", "-shm"):
            Path(str(db_swap) + suffix).unlink(missing_ok=True)
        shutil.copy2(db_other, db_swap)

        res_swap = enable_source_sync(db_swap)
        b_swap_new = Path(res_swap["pre_enable_backup"]["path"])
        self.assertTrue(res_swap["pre_enable_backup"]["created"])
        self.assertNotEqual(b_swap_new, b_swap_old)
        self.assertEqual((b_swap_old / d1_backup.SNAPSHOT).read_bytes(), snap_swap_old)

        rest_swap_old = Path(
            d1_backup.restore_backup(b_swap_old, self.root / "rest-swap-old")["path"]
        )
        rest_swap_new = Path(
            d1_backup.restore_backup(b_swap_new, self.root / "rest-swap-new")["path"]
        )
        self.assertEqual(_read_session_and_amount(rest_swap_old)[0], self.expected["session"])
        self.assertEqual(_read_session_and_amount(rest_swap_new)[0], "trip-swapped-b")

        # 4. Unverifiable cases keep DB strictly unenabled:
        # 4a. Unreadable committed content digest.
        db_err = self.root / "fresh-unverifiable" / "travel.sqlite"
        _unpack_normal_app_fixture(db_err)
        with (
            patch(
                "desktop.sync_database._committed_content_sha256",
                side_effect=sqlite3.DatabaseError("simulated content read failure"),
            ),
            self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_failed"),
        ):
            enable_source_sync(db_err)
        self.assertEqual(inspect_sync_database(db_err)["status"], "unenabled")

        # 4b. Pointer missing content_sha256 -> cannot confirm match -> stays unenabled.
        b_err = _interrupt_after_backup(db_err)
        rec_file = pre_enable_backup_record_path(db_err)
        orig_rec_bytes = rec_file.read_bytes()
        rec_no_content = json.loads(orig_rec_bytes.decode("utf-8"))
        rec_no_content.pop("content_sha256", None)
        rec_file.write_text(json.dumps(rec_no_content), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_invalid"):
            enable_source_sync(db_err)
        self.assertEqual(inspect_sync_database(db_err)["status"], "unenabled")

        # 4c. Recorded backup package manifest corrupted -> cannot confirm -> stays unenabled.
        rec_file.write_bytes(orig_rec_bytes)
        manifest_err = b_err / d1_backup.MANIFEST
        saved_manifest = manifest_err.read_bytes()
        manifest_err.write_text("{corrupt", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sync_pre_enable_backup_invalid"):
            enable_source_sync(db_err)
        self.assertEqual(inspect_sync_database(db_err)["status"], "unenabled")
        manifest_err.write_bytes(saved_manifest)


if __name__ == "__main__":
    unittest.main()
