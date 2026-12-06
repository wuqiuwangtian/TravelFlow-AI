"""Real Windows-native vs WSL cross-mode ownership and exclusion tests (Roadmap Item 10).

Exercises real Windows native Python (`windows-native`) and real WSL Python (`wsl`)
competing on the exact same temporary SQLite file on shared Windows NTFS (`C:\\Users\\...\\Temp`
<-> `/mnt/c/Users/.../Temp`), covering:
1. WSL running first -> Windows native competing via normal-app lock, enable_source_sync,
   and validate_sync_database -> Windows rejected before writing; WSL continues working.
2. Windows native running first -> WSL competing via normal-app lock, enable_source_sync,
   validate_sync_database, and ForegroundPairingServer (`serve --allow-source-sync`) ->
   WSL rejected before writing; Windows native continues working.
3. Simultaneous Windows native vs WSL startup on a brand-new shared NTFS temp DB across
   3 race pairs (app vs enable, enable vs app, enable vs enable) -> exactly one winner,
   one clean ownership rejection before writing, intact SQLite & owner record.
4. Abnormal exit (`os._exit`) on both Windows native and WSL -> foreign mode remains
   rejected while same mode reopens cleanly with preserved dataset_id.
5. Windows-native same-mode coexistence (`database_lock` + `enable_source_sync` in both
   startup orders) on NTFS.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from desktop.runtime import ROOT, database_lock, mode
from desktop.sync_database import enable_source_sync, inspect_sync_database, validate_sync_database
from desktop.tests.test_sync_database import _unpack_normal_app_fixture

WINDOWS_PYTHON = os.environ.get("TRAVELFLOW_WINDOWS_TEST_PYTHON")
SYNC_PYTHON = os.environ.get("TRAVELFLOW_SYNC_PYTHON")


def _wslpath(flag: str, path: str | Path) -> str:
    return subprocess.check_output(["wslpath", flag, str(path)], text=True).strip()


def _app_selection(db_path: Path) -> dict[str, Any]:
    return {
        "profile": "application",
        "mode": mode(),
        "project": str(ROOT),
        "backend_cwd": str(ROOT / "backend"),
        "database": str(db_path.resolve()),
    }


def _db_title_and_integrity(db_path: Path) -> tuple[str, str]:
    with closing(
        sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    ) as db:
        integrity = str(db.execute("PRAGMA integrity_check").fetchone()[0])
        title = str(db.execute("SELECT title FROM sessions LIMIT 1").fetchone()[0])
        return title, integrity


def _db_update_title(db_path: Path, new_title: str) -> None:
    with closing(sqlite3.connect(db_path.resolve(), timeout=5.0)) as db:
        db.execute("UPDATE sessions SET title = ?", (new_title,))
        db.commit()


def _run_worker(
    python_exe: str, args: list[str], *, timeout: float = 30.0
) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [python_exe, "-m", "desktop.tests.test_cross_mode_sync", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    out = proc.stdout.strip().splitlines()
    if not out:
        raise AssertionError(
            f"Worker produced no JSON output: rc={proc.returncode} stderr={proc.stderr!r}"
        )
    return proc.returncode, json.loads(out[-1])


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=True), flush=True)


def _spawn_worker(python_exe: str, args: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [python_exe, "-m", "desktop.tests.test_cross_mode_sync", *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _worker_main(argv: list[str]) -> int:
    """Subprocess entrypoint invoked in either `wsl` or `windows-native` mode."""
    action = argv[0]
    db_path = Path(argv[1]).resolve()
    current_mode = mode()

    if action == "probe-compete":
        # Attempt normal-app database_lock, enable_source_sync, and validate_sync_database.
        results: dict[str, Any] = {"mode": current_mode}
        for name, fn in (
            ("database_lock", lambda: _try_database_lock(db_path)),
            ("enable_source_sync", lambda: enable_source_sync(db_path)),
            ("validate_sync_database", lambda: validate_sync_database(db_path, allow_source=True)),
        ):
            try:
                fn()
                results[name] = {"ok": True, "error": None}
            except Exception as exc:
                results[name] = {"ok": False, "error": str(exc)}
        _emit_json(results)
        return 0

    if action == "hold-live":
        # Enable sync + hold database_lock while signaling ready, wait for release flag,
        # then perform a real SQLite business write to prove the winner keeps working!
        ready_flag = Path(argv[2])
        release_flag = Path(argv[3])
        new_title = argv[4]
        enabled = enable_source_sync(db_path)
        with database_lock(_app_selection(db_path)):
            ready_flag.write_text(
                json.dumps({"mode": current_mode, "dataset_id": enabled["dataset_id"]}),
                encoding="utf-8",
            )
            deadline = time.monotonic() + 30.0
            while not release_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            _db_update_title(db_path, new_title)
            title, integrity = _db_title_and_integrity(db_path)
        _emit_json(
            {
                "ok": True,
                "mode": current_mode,
                "dataset_id": enabled["dataset_id"],
                "title": title,
                "integrity": integrity,
            }
        )
        return 0

    if action == "race":
        # Synchronized simultaneous race: kind is "app" or "enable".
        kind = argv[2]
        ready_flag = Path(argv[3])
        go_flag = Path(argv[4])
        win_title = argv[5]
        ready_flag.write_text(current_mode, encoding="utf-8")
        deadline = time.monotonic() + 20.0
        while not go_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        try:
            if kind == "app":
                with database_lock(_app_selection(db_path)):
                    _db_update_title(db_path, win_title)
                    # Hold lock briefly so loser cannot mistake completion for emptiness.
                    time.sleep(0.15)
            elif kind == "enable":
                enabled = enable_source_sync(db_path)
                with database_lock(_app_selection(db_path)):
                    _db_update_title(db_path, win_title)
                _emit_json(
                    {
                        "ok": True,
                        "mode": current_mode,
                        "kind": kind,
                        "dataset_id": enabled["dataset_id"],
                        "win_title": win_title,
                    }
                )
                return 0
            else:
                raise ValueError(f"unknown race kind: {kind}")
        except Exception as exc:
            _emit_json({"ok": False, "mode": current_mode, "kind": kind, "error": str(exc)})
            return 1
        _emit_json({"ok": True, "mode": current_mode, "kind": kind, "win_title": win_title})
        return 0

    if action == "crash-while-holding":
        ready_flag = Path(argv[2])
        enabled = enable_source_sync(db_path)
        with database_lock(_app_selection(db_path)):
            ready_flag.write_text(
                json.dumps({"mode": current_mode, "dataset_id": enabled["dataset_id"]}),
                encoding="utf-8",
            )
            os._exit(88)

    if action == "same-mode-reopen":
        new_title = argv[2]
        re_enabled = enable_source_sync(db_path)
        with database_lock(_app_selection(db_path)):
            _db_update_title(db_path, new_title)
            title, integrity = _db_title_and_integrity(db_path)
        _emit_json(
            {
                "ok": True,
                "mode": current_mode,
                "dataset_id": re_enabled["dataset_id"],
                "reused": re_enabled["reused"],
                "title": title,
                "integrity": integrity,
            }
        )
        return 0

    if action == "exit-before-publish":
        # Exit abruptly right BEFORE os.link publishes `<db>.travelflow-owner.json`.
        from desktop import runtime as rt

        def _abort_before_link(src: Any, dst: Any) -> None:
            os._exit(91)

        with (
            patch.object(rt.os, "link", side_effect=_abort_before_link),
            database_lock(_app_selection(db_path)),
        ):
            pass
        return 0

    if action == "exit-after-publish":
        # Exit abruptly right AFTER os.link publishes complete `<db>.travelflow-owner.json`,
        # before unlinking the staged temp file or opening SQLite.
        from desktop import runtime as rt

        real_link = os.link

        def _abort_after_link(src: Any, dst: Any) -> None:
            real_link(src, dst)
            os._exit(92)

        with (
            patch.object(rt.os, "link", side_effect=_abort_after_link),
            database_lock(_app_selection(db_path)),
        ):
            pass
        return 0

    if action == "same-mode-both-orders":
        # Verify both orders (app first -> enable, and enable first -> app) on the current OS!
        db1 = Path(argv[1]).resolve()
        db2 = Path(argv[2]).resolve()
        with database_lock(_app_selection(db1)):
            e1 = enable_source_sync(db1)
            v1 = validate_sync_database(db1, allow_source=True)
            _db_update_title(db1, f"{current_mode}-order1")
        e2 = enable_source_sync(db2)
        with database_lock(_app_selection(db2)):
            v2 = validate_sync_database(db2, allow_source=True)
            _db_update_title(db2, f"{current_mode}-order2")
        _emit_json(
            {
                "ok": True,
                "mode": current_mode,
                "ds1": e1["dataset_id"],
                "v1": v1.dataset_id,
                "ds2": e2["dataset_id"],
                "v2": v2.dataset_id,
            }
        )
        return 0

    raise ValueError(f"Unknown action: {action}")


def _try_database_lock(db_path: Path) -> None:
    with database_lock(_app_selection(db_path)):
        pass


@unittest.skipUnless(
    mode() == "wsl" and WINDOWS_PYTHON,
    "Requires WSL and TRAVELFLOW_WINDOWS_TEST_PYTHON pointing to Windows native Python",
)
class CrossModeSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        assert WINDOWS_PYTHON is not None
        win_temp = json.loads(
            subprocess.check_output(
                [
                    WINDOWS_PYTHON,
                    "-c",
                    "import tempfile, json; print(json.dumps(tempfile.gettempdir()))",
                ],
                timeout=20,
            )
        )
        self._tmp = tempfile.TemporaryDirectory(
            dir=_wslpath("-u", win_temp), prefix="tf-cross-sync-"
        )
        self.addCleanup(self._tmp.cleanup)
        self.ntfs_dir = Path(self._tmp.name).resolve()

    def _make_ntfs_db(self, name: str) -> tuple[Path, str]:
        db_wsl = self.ntfs_dir / name / "travel.sqlite"
        _unpack_normal_app_fixture(db_wsl)
        return db_wsl, _wslpath("-w", db_wsl)

    def test_wsl_first_blocks_windows_native_while_wsl_continues(self) -> None:
        assert WINDOWS_PYTHON is not None
        db_wsl, db_win = self._make_ntfs_db("wsl-first")

        enabled = enable_source_sync(db_wsl)
        ds_id = enabled["dataset_id"]

        # Hold WSL normal-app database_lock AND optionally run real WSL sync server subprocess!
        sync_proc: subprocess.Popen[str] | None = None
        sync_state = self.ntfs_dir / "wsl-first-sync-state"
        with database_lock(_app_selection(db_wsl)):
            if SYNC_PYTHON and Path(SYNC_PYTHON).is_file():
                sync_proc = subprocess.Popen(
                    [
                        SYNC_PYTHON,
                        "-m",
                        "desktop.lan_pairing",
                        "serve",
                        "--state-dir",
                        str(sync_state),
                        "--bind",
                        "127.0.0.1",
                        "--port",
                        "0",
                        "--trip-db",
                        str(db_wsl),
                        "--allow-source-sync",
                    ],
                    cwd=ROOT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                assert sync_proc.stdout is not None
                first_line = sync_proc.stdout.readline()
                self.assertTrue(first_line, "WSL sync server failed to start on NTFS DB")
            try:
                # Real Windows native Python competes on the exact same NTFS file!
                rc, win_res = _run_worker(WINDOWS_PYTHON, ["probe-compete", db_win])
                self.assertEqual(rc, 0)
                self.assertEqual(win_res["mode"], "windows-native")
                for op in ("database_lock", "enable_source_sync", "validate_sync_database"):
                    self.assertFalse(win_res[op]["ok"], f"Windows unexpectedly allowed {op}")
                    self.assertIn("归属其他", win_res[op]["error"])
                self.assertIn("sync_owner_mismatch", win_res["enable_source_sync"]["error"])
                self.assertIn("sync_owner_mismatch", win_res["validate_sync_database"]["error"])

                # WSL continues writing undisturbed!
                _db_update_title(db_wsl, "WSL 持续编辑成功")
                title, integrity = _db_title_and_integrity(db_wsl)
                self.assertEqual(title, "WSL 持续编辑成功")
                self.assertEqual(integrity, "ok")
                self.assertEqual(
                    validate_sync_database(db_wsl, allow_source=True).dataset_id, ds_id
                )
            finally:
                if sync_proc is not None:
                    sync_proc.terminate()
                    sync_proc.communicate(timeout=10)

        owner = json.loads(
            db_wsl.with_name(db_wsl.name + ".travelflow-owner.json").read_text(encoding="utf-8")
        )
        self.assertEqual(owner["mode"], "wsl")

    def test_windows_first_blocks_wsl_while_windows_continues(self) -> None:
        assert WINDOWS_PYTHON is not None
        db_wsl, db_win = self._make_ntfs_db("win-first")
        ready = self.ntfs_dir / "win-ready.json"
        release = self.ntfs_dir / "win-release.flag"

        win_proc = _spawn_worker(
            WINDOWS_PYTHON,
            [
                "hold-live",
                db_win,
                _wslpath("-w", ready),
                _wslpath("-w", release),
                "Windows 持续编辑成功",
            ],
        )
        try:
            deadline = time.monotonic() + 20.0
            while not ready.exists() and time.monotonic() < deadline:
                if win_proc.poll() is not None:
                    out, err = win_proc.communicate(timeout=5)
                    self.fail(f"Windows holder exited early: rc={win_proc.returncode} {err} {out}")
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "Windows holder did not signal ready")

            # WSL competes across ALL 3 Python entrypoints AND real desktop.lan_pairing serve CLI!
            rc, wsl_res = _run_worker(sys.executable, ["probe-compete", str(db_wsl)])
            self.assertEqual(rc, 0)
            self.assertEqual(wsl_res["mode"], "wsl")
            for op in ("database_lock", "enable_source_sync", "validate_sync_database"):
                self.assertFalse(wsl_res[op]["ok"], f"WSL unexpectedly allowed {op}")
                self.assertIn("归属其他", wsl_res[op]["error"])

            if SYNC_PYTHON and Path(SYNC_PYTHON).is_file():
                srv_proc = subprocess.run(
                    [
                        SYNC_PYTHON,
                        "-m",
                        "desktop.lan_pairing",
                        "serve",
                        "--state-dir",
                        str(self.ntfs_dir / "wsl-rejected-sync-state"),
                        "--bind",
                        "127.0.0.1",
                        "--port",
                        "0",
                        "--trip-db",
                        str(db_wsl),
                        "--allow-source-sync",
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertNotEqual(srv_proc.returncode, 0)
                self.assertIn("sync_owner_mismatch", srv_proc.stderr)
                self.assertIn("归属其他", srv_proc.stderr)

            # Release Windows native holder -> Windows finishes its own write cleanly!
            release.write_text("go\n", encoding="utf-8")
            out, err = win_proc.communicate(timeout=20)
            self.assertEqual(win_proc.returncode, 0, f"stderr={err!r} out={out!r}")
            win_done = json.loads(out.strip().splitlines()[-1])
            self.assertTrue(win_done["ok"])
            self.assertEqual(win_done["mode"], "windows-native")
            self.assertEqual(win_done["title"], "Windows 持续编辑成功")
            self.assertEqual(win_done["integrity"], "ok")
        finally:
            if win_proc.poll() is None:
                release.write_text("go\n", encoding="utf-8")
                win_proc.kill()
                win_proc.wait(timeout=5)

        owner = json.loads(
            db_wsl.with_name(db_wsl.name + ".travelflow-owner.json").read_text(encoding="utf-8")
        )
        self.assertEqual(owner["mode"], "windows-native")

    def test_simultaneous_windows_and_wsl_startup_one_wins_one_fails_closed(self) -> None:
        assert WINDOWS_PYTHON is not None
        for idx, (win_kind, wsl_kind) in enumerate(
            (("app", "app"), ("app", "enable"), ("enable", "app"), ("enable", "enable"))
        ):
            db_wsl, db_win = self._make_ntfs_db(f"race-{idx}-{win_kind}-{wsl_kind}")
            win_ready = self.ntfs_dir / f"race-{idx}-win.ready"
            wsl_ready = self.ntfs_dir / f"race-{idx}-wsl.ready"
            go_flag = self.ntfs_dir / f"race-{idx}.go"

            win_proc = _spawn_worker(
                WINDOWS_PYTHON,
                [
                    "race",
                    db_win,
                    win_kind,
                    _wslpath("-w", win_ready),
                    _wslpath("-w", go_flag),
                    f"WIN-WON-{idx}",
                ],
            )
            wsl_proc = _spawn_worker(
                sys.executable,
                [
                    "race",
                    str(db_wsl),
                    wsl_kind,
                    str(wsl_ready),
                    str(go_flag),
                    f"WSL-WON-{idx}",
                ],
            )
            try:
                deadline = time.monotonic() + 20.0
                while (
                    not (win_ready.exists() and wsl_ready.exists()) and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                self.assertTrue(win_ready.exists() and wsl_ready.exists(), "Racers not ready")
                go_flag.write_text("go\n", encoding="utf-8")

                win_out, win_err = win_proc.communicate(timeout=20)
                wsl_out, wsl_err = wsl_proc.communicate(timeout=20)
                win_res = json.loads(win_out.strip().splitlines()[-1])
                wsl_res = json.loads(wsl_out.strip().splitlines()[-1])

                winners = [r for r in (win_res, wsl_res) if r["ok"]]
                losers = [r for r in (win_res, wsl_res) if not r["ok"]]
                self.assertEqual(
                    len(winners), 1, f"win={win_res} wsl={wsl_res} errs={win_err}/{wsl_err}"
                )
                self.assertEqual(len(losers), 1, f"win={win_res} wsl={wsl_res}")

                winner, loser = winners[0], losers[0]
                # Atomic stage-and-link ensures loser sees ONLY complete foreign ownership,
                # never a 0-byte or half-written owner record.
                self.assertIn("归属其他", loser["error"], f"Unexpected loser error: {loser}")
                self.assertNotIn(
                    "尚未写完或已损坏", loser["error"], f"Observed incomplete owner: {loser}"
                )
                owner = json.loads(
                    db_wsl.with_name(db_wsl.name + ".travelflow-owner.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(owner["mode"], winner["mode"])
                title, integrity = _db_title_and_integrity(db_wsl)
                self.assertEqual(integrity, "ok")
                self.assertEqual(title, winner["win_title"])
            finally:
                for p in (win_proc, wsl_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)

    def test_abnormal_exit_keeps_cross_mode_blocked_and_allows_same_mode_reopen(self) -> None:
        assert WINDOWS_PYTHON is not None
        # Case 1: Windows native crashes abnormally -> WSL still blocked; Windows reopens cleanly.
        db1_wsl, db1_win = self._make_ntfs_db("crash-win")
        ready1 = self.ntfs_dir / "crash-win.ready"
        p_win = _spawn_worker(
            WINDOWS_PYTHON, ["crash-while-holding", db1_win, _wslpath("-w", ready1)]
        )
        p_win.communicate(timeout=20)
        self.assertEqual(p_win.returncode, 88)
        ds1 = json.loads(ready1.read_text(encoding="utf-8"))["dataset_id"]

        rc, wsl_blocked = _run_worker(sys.executable, ["probe-compete", str(db1_wsl)])
        self.assertEqual(rc, 0)
        self.assertFalse(wsl_blocked["database_lock"]["ok"])
        self.assertFalse(wsl_blocked["enable_source_sync"]["ok"])
        self.assertIn("归属其他", wsl_blocked["enable_source_sync"]["error"])

        rc, win_reopened = _run_worker(
            WINDOWS_PYTHON, ["same-mode-reopen", db1_win, "Windows 异常退出后重开"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(win_reopened["ok"] and win_reopened["reused"])
        self.assertEqual(win_reopened["dataset_id"], ds1)
        self.assertEqual(win_reopened["title"], "Windows 异常退出后重开")
        self.assertEqual(win_reopened["integrity"], "ok")

        # Case 2: WSL crashes abnormally -> Windows still blocked; WSL reopens cleanly.
        db2_wsl, db2_win = self._make_ntfs_db("crash-wsl")
        ready2 = self.ntfs_dir / "crash-wsl.ready"
        p_wsl = _spawn_worker(sys.executable, ["crash-while-holding", str(db2_wsl), str(ready2)])
        p_wsl.communicate(timeout=20)
        self.assertEqual(p_wsl.returncode, 88)
        ds2 = json.loads(ready2.read_text(encoding="utf-8"))["dataset_id"]

        rc, win_blocked = _run_worker(WINDOWS_PYTHON, ["probe-compete", db2_win])
        self.assertEqual(rc, 0)
        self.assertFalse(win_blocked["database_lock"]["ok"])
        self.assertFalse(win_blocked["enable_source_sync"]["ok"])
        self.assertIn("归属其他", win_blocked["enable_source_sync"]["error"])

        rc, wsl_reopened = _run_worker(
            sys.executable, ["same-mode-reopen", str(db2_wsl), "WSL 异常退出后重开"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(wsl_reopened["ok"] and wsl_reopened["reused"])
        self.assertEqual(wsl_reopened["dataset_id"], ds2)
        self.assertEqual(wsl_reopened["title"], "WSL 异常退出后重开")
        self.assertEqual(wsl_reopened["integrity"], "ok")
        self.assertEqual(inspect_sync_database(db2_wsl)["dataset_id"], ds2)

    def test_publish_before_and_after_exit_same_mode_retry_and_existing_owner_protection(
        self,
    ) -> None:
        """Verify pre-publish and post-publish exits on shared NTFS for both Windows and WSL."""
        assert WINDOWS_PYTHON is not None
        for label, py_exe, other_py, expected_mode in (
            ("win", WINDOWS_PYTHON, sys.executable, "windows-native"),
            ("wsl", sys.executable, WINDOWS_PYTHON, "wsl"),
        ):
            # 1. Pre-publish exit: owner file does NOT exist (unclaimed); same-mode retry succeeds!
            db_pre_wsl, db_pre_win = self._make_ntfs_db(f"pre-pub-{label}")
            db_arg = db_pre_win if expected_mode == "windows-native" else str(db_pre_wsl)
            owner_pre = db_pre_wsl.with_name(db_pre_wsl.name + ".travelflow-owner.json")

            p_pre = _spawn_worker(py_exe, ["exit-before-publish", db_arg])
            p_pre.communicate(timeout=20)
            self.assertEqual(p_pre.returncode, 91)
            self.assertFalse(owner_pre.exists(), f"{label} left owner file on pre-publish exit")
            self.assertEqual(inspect_sync_database(db_pre_wsl)["status"], "unenabled")

            rc, retried_pre = _run_worker(
                py_exe, ["same-mode-reopen", db_arg, f"{label}-pre-publish-retry-ok"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(retried_pre["ok"])
            self.assertEqual(retried_pre["mode"], expected_mode)
            self.assertEqual(retried_pre["title"], f"{label}-pre-publish-retry-ok")
            self.assertEqual(retried_pre["integrity"], "ok")
            self.assertEqual(
                json.loads(owner_pre.read_text(encoding="utf-8"))["mode"], expected_mode
            )

            # 2. Post-publish exit: owner file ALREADY contains complete valid JSON; foreign mode
            #    is rejected with complete-owner message (and existing bytes preserved), while
            #    same-mode retry succeeds cleanly!
            db_post_wsl, db_post_win = self._make_ntfs_db(f"post-pub-{label}")
            db_post_arg = db_post_win if expected_mode == "windows-native" else str(db_post_wsl)
            other_arg = str(db_post_wsl) if expected_mode == "windows-native" else db_post_win
            owner_post = db_post_wsl.with_name(db_post_wsl.name + ".travelflow-owner.json")

            p_post = _spawn_worker(py_exe, ["exit-after-publish", db_post_arg])
            p_post.communicate(timeout=20)
            self.assertEqual(p_post.returncode, 92)
            self.assertTrue(owner_post.is_file(), f"{label} missing owner after post-publish exit")
            published_bytes = owner_post.read_bytes()
            self.assertEqual(json.loads(published_bytes)["mode"], expected_mode)

            # Foreign mode immediately sees complete ownership (never incomplete/corrupt) and
            # preserves the existing owner file byte-for-byte.
            rc, foreign_res = _run_worker(other_py, ["probe-compete", other_arg])
            self.assertEqual(rc, 0)
            for op in ("database_lock", "enable_source_sync", "validate_sync_database"):
                self.assertFalse(foreign_res[op]["ok"], f"Foreign mode allowed {op}")
                self.assertIn("归属其他", foreign_res[op]["error"])
                self.assertNotIn("尚未写完或已损坏", foreign_res[op]["error"])
            self.assertEqual(owner_post.read_bytes(), published_bytes)

            # Same-mode retry succeeds cleanly and preserves the existing owner record bytes.
            rc, retried_post = _run_worker(
                py_exe, ["same-mode-reopen", db_post_arg, f"{label}-post-publish-retry-ok"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(retried_post["ok"])
            self.assertEqual(retried_post["mode"], expected_mode)
            self.assertEqual(retried_post["title"], f"{label}-post-publish-retry-ok")
            self.assertEqual(retried_post["integrity"], "ok")
            self.assertEqual(owner_post.read_bytes(), published_bytes)

    def test_same_mode_windows_native_both_orders_on_ntfs(self) -> None:
        assert WINDOWS_PYTHON is not None
        _, db1_win = self._make_ntfs_db("win-same-order1")
        _, db2_win = self._make_ntfs_db("win-same-order2")
        rc, res = _run_worker(WINDOWS_PYTHON, ["same-mode-both-orders", db1_win, db2_win])
        self.assertEqual(rc, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "windows-native")
        self.assertEqual(res["ds1"], res["v1"])
        self.assertEqual(res["ds2"], res["v2"])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in (
        "probe-compete",
        "hold-live",
        "race",
        "crash-while-holding",
        "same-mode-reopen",
        "exit-before-publish",
        "exit-after-publish",
        "same-mode-both-orders",
    ):
        raise SystemExit(_worker_main(sys.argv[1:]))
    unittest.main()
