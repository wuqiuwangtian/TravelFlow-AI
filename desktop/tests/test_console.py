"""Management permissions, confirmation and actual HTTP identity monitoring."""

import json
import os
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from desktop.console import Console, close_console, console_request, open_console
from desktop.lan_pairing import compute_sas_code, pinned_https_request
from desktop.lan_sync import LanSyncManager, sync_backend_python
from desktop.runtime import AlreadyRunning, check_services, prepare


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="travelflow console 中文 ")
        self.folder = prepare(Path(self.temporary.name))

    def tearDown(self):
        close_console(self.folder)
        self.temporary.cleanup()

    def test_poll_started_before_pairing_does_not_clear_new_bundle(self):
        manager = LanSyncManager(self.folder)
        new_bundle = {"trip": {"travel_id": "selected"}}

        def publish_during_poll(*args, **kwargs):
            with manager._lock:
                manager._latest_pairing = new_bundle
            return None

        with patch.object(manager, "_control_call", side_effect=publish_during_poll):
            self.assertIsNone(manager.snapshot()["pairing"])
        self.assertIs(manager._latest_pairing, new_bundle)

    def test_reopen_reuses_console_and_http_rejects_unauthorized_clients(self):
        record = open_console(self.folder, browser=False)
        self.assertEqual(record["instance"], open_console(self.folder, browser=False)["instance"])
        base = f"http://127.0.0.1:{record['port']}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for headers in (
            {},
            {"X-TravelFlow-Control": record["token"], "Origin": "https://external.invalid"},
            {"X-TravelFlow-Control": record["token"], "Host": "external.invalid"},
        ):
            req = urllib.request.Request(base + "/api/state", headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as raised:
                opener.open(req)
            self.assertEqual(raised.exception.code, 403)
            raised.exception.close()
        state = console_request(record, "/api/state")
        self.assertIsNone(state["runtime"])
        self.assertNotIn(record["token"], json.dumps(state))
        with opener.open(base) as response:
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertNotIn(record["token"], response.read().decode())
        with self.assertRaises(urllib.error.HTTPError) as raised:
            console_request(record, "/api/close", {})
        self.assertEqual(raised.exception.code, 409)
        raised.exception.close()

    def test_browser_failure_preserves_manager_and_retry_reuses_identity(self):
        record = open_console(self.folder, browser=False)
        for failure in (
            False,
            webbrowser.Error("private-launch-value"),
            OSError("private-launch-value"),
        ):
            options = (
                {"side_effect": failure}
                if isinstance(failure, Exception)
                else {"return_value": failure}
            )
            with (
                self.subTest(failure=type(failure).__name__),
                patch("desktop.console.webbrowser.open", **options),
            ):
                with self.assertRaises(RuntimeError) as raised:
                    open_console(self.folder)
                self.assertNotIn("private-launch-value", str(raised.exception))
                self.assertNotIn(record["token"], str(raised.exception))
                self.assertEqual(console_request(record)["instance"], record["instance"])
                self.assertIsNone(console_request(record, "/api/state")["runtime"])
        with patch("desktop.console.webbrowser.open", return_value=True) as opening:
            self.assertEqual(open_console(self.folder)["instance"], record["instance"])
            opening.assert_called_once_with(f"http://127.0.0.1:{record['port']}/#{record['token']}")

    def test_preview_and_failed_confirmation_never_open_database(self):
        state = Console(self.folder)
        state.inspect({"profile": "application-qa", "ports": [18021, 18022]})
        selected = Path(state.preview["selection"]["database"])
        self.assertFalse(selected.exists())
        old_confirmation = state.preview["confirmation"]
        state.inspect({"profile": "application-qa", "ports": [18021, 18022]})
        with self.assertRaises(ValueError):
            state.launch({"confirmation": old_confirmation})
        with self.assertRaises(ValueError):
            state.launch({"confirmation": "wrong"})
        self.assertFalse(selected.exists())
        with self.assertRaises(ValueError):
            state.inspect({"profile": "application-qa", "ports": [18021, 18021]})
        with self.assertRaises(ValueError):
            state.inspect(
                {"profile": "application-qa", "ports": [18021, 18022], "env_file": "private.env"}
            )

    def test_preparation_job_rejects_duplicate_operations_and_reports_failure(self):
        state = Console(self.folder)
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            release.wait(5)
            raise RuntimeError("fixture preparation failed")

        with patch("desktop.console.prepare_application", blocked):
            state.submit("prepare", {})
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(AlreadyRunning):
                    state.submit("prepare", {})
            finally:
                release.set()
            deadline = time.monotonic() + 3
            while state.snapshot()["busy"] and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(state.snapshot()["error"], "fixture preparation failed")
        self.assertIsNone(state.snapshot()["busy"])

    def test_unverified_runtime_is_not_reported_as_stopped_or_removed(self):
        state = Console(self.folder)
        state.active = prepare(self.folder / "stale")
        path = state.active / "runtime.json"
        path.write_text("broken fixture", encoding="utf-8")
        self.assertTrue(state.snapshot()["runtime_unverified"])
        with self.assertRaises(RuntimeError):
            state.stop_application()
        self.assertEqual(path.read_text(), "broken fixture")

    def test_live_health_rejects_changed_identity_and_keeps_original_paths(self):
        original = {"instance": "this-run", "role": "backend", "database": "expected.sqlite"}
        reply = dict(original)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def checked():
                return check_services(
                    [server.server_port],
                    [(None, None, None, "/health", None)],
                    [original],
                    "this-run",
                    "fixture",
                )

            self.assertTrue(checked()[0]["healthy"])
            reply["database"] = "unexpected.sqlite"
            result = checked()[0]
            self.assertFalse(result["healthy"])
            self.assertEqual(result["database"], "expected.sqlite")
            reply.clear()
            reply.update(original)
            self.assertTrue(checked()[0]["healthy"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)

    def _wait_idle(self, record, *, timeout=35.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snap = console_request(record, "/api/state")
            if not snap["busy"]:
                return snap
            time.sleep(0.1)
        self.fail("Console action did not finish in time")

    @unittest.skipUnless(sync_backend_python() is not None, "Requires backend Python 3.13+ venv")
    def test_console_lan_sync_lifecycle_unauthorized_authorized_revoked_and_restart(self):
        record = open_console(self.folder, browser=False)
        console_request(
            record,
            "/api/sync-start",
            {"bind_host": "127.0.0.1", "port": 0, "san_ips": ""},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        sync = snap["sync"]
        self.assertTrue(sync["running"])
        self.assertTrue(sync["exchange_enabled"])
        pairing = sync["pairing"]
        self.assertIsNotNone(pairing)
        self.assertNotIn("control_token", sync["pairing_json"])
        self.assertNotIn("control_port", sync["pairing_json"])
        self.assertNotIn(record["token"], json.dumps(snap))

        # Verify pairing-state/control.json token never leaks into /api/state.
        ctrl_json = json.loads(
            (self.folder / "lan-sync" / "pairing-state" / "control.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn(ctrl_json["control_token"], json.dumps(snap))

        host = pairing["lan_host"]
        port1 = pairing["lan_port"]
        pin = pairing["cert_sha256"]
        trip = pairing["trip"]
        expected_trip_keys = {
            "title",
            "dataset_id",
            "travel_id",
            "branch_id",
            "current_revision_id",
        }
        # Default single-trip path MUST preserve the exact 5-field trip payload readable by 1cb57ff
        # on first start, re-generation (open-pairing), and copied pairing_json.
        self.assertEqual(set(trip.keys()), expected_trip_keys)
        self.assertEqual(
            set(json.loads(sync["pairing_json"])["trip"].keys()),
            expected_trip_keys,
        )
        console_request(record, "/api/sync-open-pairing", {"ttl_seconds": 120})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        sync = snap["sync"]
        pairing = sync["pairing"]
        self.assertIsNotNone(pairing)
        trip = pairing["trip"]
        self.assertEqual(set(trip.keys()), expected_trip_keys)
        self.assertEqual(
            set(json.loads(sync["pairing_json"])["trip"].keys()),
            expected_trip_keys,
        )
        # First auto-selected port must be persisted immediately for reuse on restart.
        self.assertGreater(port1, 0)
        self.assertEqual(sync["config"]["port"], port1)
        paired_id = "ref-android-paired-alpha"
        biz_id = "ref-android-biz-omega-9"
        self.assertNotEqual(paired_id, biz_id)
        nonce = secrets.token_hex(16)

        # 1. Reference client initiates pairing using ONLY the bundle from console state.
        st_req, req = pinned_https_request(
            host,
            port1,
            "POST",
            "/pair/request",
            expected_cert_sha256=pin,
            body={
                "pairing_session_id": pairing["pairing_session_id"],
                "pairing_code": pairing["pairing_code"],
                "device_id": paired_id,
                "device_name": "Console Reference Phone",
                "client_nonce": nonce,
            },
        )
        self.assertEqual(st_req, 200)
        sas = compute_sas_code(
            pairing_code=pairing["pairing_code"],
            cert_sha256=pin,
            pairing_session_id=pairing["pairing_session_id"],
            device_id=paired_id,
            client_nonce=nonce,
            server_nonce=req["server_nonce"],
        )
        self.assertEqual(sas, req["sas_code"])

        # Console state exposes the pending request with device name & 6-digit SAS code.
        snap = console_request(record, "/api/state")
        pending = snap["sync"]["pending_requests"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["device_id"], paired_id)
        self.assertEqual(pending[0]["sas_code"], sas)

        # Wrong SAS code is rejected cleanly.
        wrong_sas = "000000" if sas != "000000" else "999999"
        console_request(
            record,
            "/api/sync-approve",
            {"request_id": req["request_id"], "sas_code": wrong_sas},
        )
        snap_err = self._wait_idle(record)
        self.assertIn("短码不匹配", snap_err["error"] or "")

        # Right SAS code approves pairing; client claims token.
        console_request(
            record,
            "/api/sync-approve",
            {"request_id": req["request_id"], "sas_code": sas},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])

        st_done, done = pinned_https_request(
            host,
            port1,
            "POST",
            "/pair/complete",
            expected_cert_sha256=pin,
            body={
                "request_id": req["request_id"],
                "device_id": paired_id,
                "client_nonce": nonce,
                "sas_code": sas,
            },
        )
        self.assertEqual(st_done, 200)
        auth_headers = {
            "Authorization": f"Bearer {done['device_token']}",
            "X-Device-Id": paired_id,
        }

        # 2. BEFORE separate trip authorization -> 403 exchange_not_authorized, zero writes,
        #    AND console surfaces the observed business source_device_id for desktop verification.
        create_raw = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": trip["dataset_id"],
                    "source_device_id": biz_id,
                    "operation_id": "op-console-ui-1",
                },
                "target": {
                    "travel_id": trip["travel_id"],
                    "branch_id": trip["branch_id"],
                    "entity_id": "console-metro-1",
                },
                "expected_revision_id": trip["current_revision_id"],
                "payload": {
                    "title": "机场快轨",
                    "amount_cents": 1723,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "transport",
                    "day": None,
                    "activity_id": None,
                    "notes": "管理界面实测",
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        lookup_raw = json.dumps(
            {
                "profile": "p1-host-query-1",
                "kind": "receipt.lookup",
                "operation": {
                    "dataset_id": trip["dataset_id"],
                    "source_device_id": biz_id,
                    "operation_id": "op-console-ui-1",
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

        for route, raw in (
            ("/exchange/expense-create", create_raw),
            ("/exchange/receipt-lookup", lookup_raw),
            ("/exchange/expense-patch/pull", b"{}"),
        ):
            st_pre, res_pre = pinned_https_request(
                host,
                port1,
                "POST",
                route,
                expected_cert_sha256=pin,
                raw_body=raw,
                headers=auth_headers,
            )
            self.assertEqual(st_pre, 403)
            self.assertEqual(res_pre["error"], "exchange_not_authorized")

        snap_obs = console_request(record, "/api/state")
        observed = snap_obs["sync"]["observed_source_devices"].get(paired_id)
        self.assertIsNotNone(observed)
        self.assertEqual(observed["source_device_id"], biz_id)

        # Empty source_device_id must be rejected rather than defaulting to paired_id.
        console_request(
            record,
            "/api/sync-authorize",
            {"device_id": paired_id, "source_device_id": ""},
        )
        snap_empty = self._wait_idle(record)
        self.assertIn("业务设备标识", snap_empty["error"] or "")

        # 3. Separately authorize the isolated test trip using the distinct business source ID.
        #    Independent full-branch snapshot read MUST default to OFF (0) when omitted!
        console_request(
            record,
            "/api/sync-authorize",
            {"device_id": paired_id, "source_device_id": biz_id},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertEqual(len(snap["sync"]["exchange_grants"]), 1)
        self.assertEqual(snap["sync"]["exchange_grants"][0]["source_device_id"], biz_id)
        self.assertEqual(snap["sync"]["exchange_grants"][0]["can_read_expense_snapshot"], 0)
        self.assertEqual(snap["sync"]["exchange_grants"][0]["can_read_itinerary_snapshot"], 0)

        # BEFORE explicit snapshot/itinerary grants -> both snapshot endpoints return 403!
        for snap_route in ("/exchange/expense-snapshot", "/exchange/itinerary-snapshot"):
            st_snap_denied, res_snap_denied = pinned_https_request(
                host,
                port1,
                "GET",
                snap_route,
                expected_cert_sha256=pin,
                headers=auth_headers,
            )
            self.assertEqual(st_snap_denied, 403)
            self.assertEqual(res_snap_denied, {"ok": False, "error": "unauthorized"})

        # AFTER trip authorization -> expense.create & receipt.lookup succeed!
        st_c, res_c = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=create_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_c, 200)
        self.assertTrue(res_c["ok"])
        v_created = res_c["receipt"]["result_revision_id"]

        st_l, res_l = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_l, 200)
        self.assertEqual(res_l["receipt"]["result_revision_id"], v_created)

        # Explicitly grant independent full-branch snapshot read via console management API.
        console_request(
            record,
            "/api/sync-snapshot-permission",
            {"device_id": paired_id, "can_read_expense_snapshot": True},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertEqual(snap["sync"]["exchange_grants"][0]["can_read_expense_snapshot"], 1)

        st_snap_ok, res_snap_ok = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_snap_ok, 200)
        self.assertTrue(res_snap_ok["ok"])
        self.assertEqual(res_snap_ok["access_mode"], "read_only")
        self.assertEqual(res_snap_ok["snapshot"]["revision_id"], v_created)
        self.assertEqual(res_snap_ok["snapshot"]["ledger_summary"]["paid_cents"], 8635 + 1723)
        self.assertTrue(
            all(e["mobile_editable"] is False for e in res_snap_ok["snapshot"]["expenses"])
        )

        # Even with expense snapshot granted, itinerary snapshot MUST STILL be 403 until granted!
        st_it_still_denied, res_it_still_denied = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_it_still_denied, 403)
        self.assertEqual(res_it_still_denied, {"ok": False, "error": "unauthorized"})

        # Explicitly grant independent day-by-day itinerary read via console management API.
        console_request(
            record,
            "/api/sync-itinerary-snapshot-permission",
            {"device_id": paired_id, "can_read_itinerary_snapshot": True},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertEqual(snap["sync"]["exchange_grants"][0]["can_read_itinerary_snapshot"], 1)
        st_it_ok, res_it_ok = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_it_ok, 200)
        self.assertTrue(res_it_ok["ok"])
        self.assertEqual(res_it_ok["access_mode"], "read_only")
        self.assertEqual(res_it_ok["snapshot"]["revision_id"], v_created)
        self.assertEqual([d["day"] for d in res_it_ok["snapshot"]["days"]], [1, 2, 3])

        snap = console_request(record, "/api/state")
        self.assertEqual(snap["sync"]["trip"]["expense_count"], 2)
        self.assertEqual(snap["sync"]["trip"]["paid_cents"], 8635 + 1723)

        # 4. Stop sync service -> restart WITHOUT passing port -> MUST reuse EXACT port1!
        console_request(record, "/api/sync-stop", {})
        snap = self._wait_idle(record)
        self.assertFalse(snap["sync"]["running"])
        self.assertEqual(snap["sync"]["cert_sha256"], pin)
        self.assertEqual(snap["sync"]["config"]["port"], port1)
        self.assertEqual(len(snap["sync"]["exchange_grants"]), 1)

        # If original port1 is occupied by another listener, sync-start must report it clearly.
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind((host, port1))
            blocker.listen(1)
            console_request(record, "/api/sync-start", {})
            snap_busy = self._wait_idle(record)
            self.assertFalse(snap_busy["sync"]["running"])
            self.assertIn("已被占用", snap_busy["error"] or "")
            self.assertIn(str(port1), snap_busy["error"] or "")
            self.assertEqual(snap_busy["sync"]["config"]["port"], port1)
        finally:
            blocker.close()

        # Once freed, sync-start rebinds exact port1; client reconnects with ONLY original
        # (host, port1, pin, token) to retrieve the committed receipt!
        console_request(record, "/api/sync-start", {})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertTrue(snap["sync"]["running"])
        self.assertEqual(snap["sync"]["cert_sha256"], pin)
        self.assertEqual(snap["sync"]["lan_port"], port1)
        st_l2, res_l2 = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_l2, 200)
        self.assertEqual(res_l2["receipt"]["result_revision_id"], v_created)

        # 5. Full console close & reopen BEFORE revocation -> MUST still reuse exact port1
        #    so the paired client retrieves the original receipt using first-saved endpoint!
        close_console(self.folder)
        record_mid = open_console(self.folder, browser=False)
        snap_mid = console_request(record_mid, "/api/state")
        self.assertFalse(snap_mid["sync"]["running"])
        self.assertEqual(snap_mid["sync"]["cert_sha256"], pin)
        self.assertEqual(snap_mid["sync"]["config"]["port"], port1)

        console_request(record_mid, "/api/sync-start", {})
        snap_mid = self._wait_idle(record_mid)
        self.assertIsNone(snap_mid["error"])
        self.assertEqual(snap_mid["sync"]["lan_port"], port1)
        st_l3, res_l3 = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_l3, 200)
        self.assertEqual(res_l3["receipt"]["result_revision_id"], v_created)

        # Snapshot & itinerary read permissions persist across service restart & console reopen.
        st_snap_re, res_snap_re = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_snap_re, 200)
        self.assertEqual(res_snap_re["snapshot"]["ledger_summary"]["paid_cents"], 8635 + 1723)
        st_it_re, res_it_re = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_it_re, 200)
        self.assertEqual([d["day"] for d in res_it_re["snapshot"]["days"]], [1, 2, 3])

        # Independently revoke ONLY itinerary read -> 403 on itinerary while expense snapshot 200.
        console_request(
            record_mid,
            "/api/sync-itinerary-snapshot-permission",
            {"device_id": paired_id, "can_read_itinerary_snapshot": False},
        )
        snap_it_off = self._wait_idle(record_mid)
        self.assertIsNone(snap_it_off["error"])
        self.assertEqual(
            snap_it_off["sync"]["exchange_grants"][0]["can_read_itinerary_snapshot"], 0
        )
        st_it_rev, res_it_rev = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_it_rev, 403)
        self.assertEqual(res_it_rev, {"ok": False, "error": "unauthorized"})
        st_snap_still_ok, _ = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_snap_still_ok, 200)

        # Independently revoke ONLY snapshot read via console -> snapshot 403 unauthorized,
        # while receipt.lookup remains working (200 OK)!
        console_request(
            record_mid,
            "/api/sync-snapshot-permission",
            {"device_id": paired_id, "can_read_expense_snapshot": False},
        )
        snap_sp_off = self._wait_idle(record_mid)
        self.assertIsNone(snap_sp_off["error"])
        self.assertEqual(snap_sp_off["sync"]["exchange_grants"][0]["can_read_expense_snapshot"], 0)
        st_snap_rev, res_snap_rev = pinned_https_request(
            host,
            port1,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=auth_headers,
        )
        self.assertEqual(st_snap_rev, 403)
        self.assertEqual(res_snap_rev, {"ok": False, "error": "unauthorized"})
        st_l4, res_l4 = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_l4, 200)
        self.assertEqual(res_l4["receipt"]["result_revision_id"], v_created)

        # 6. Revoke device via console -> immediately rejected with 403 device_revoked.
        console_request(record_mid, "/api/sync-revoke", {"device_id": paired_id})
        snap = self._wait_idle(record_mid)
        self.assertIsNone(snap["error"])
        self.assertEqual(snap["sync"]["exchange_grants"], [])
        self.assertEqual(snap["sync"]["devices"][0]["status"], "revoked")

        st_rev, res_rev = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_rev, 403)
        self.assertEqual(res_rev["error"], "device_revoked")

        # 7. Full console exit & reopen after revocation: persisted cert, port, revoked status
        #    and ledger remain intact, and revoked device stays blocked on exact port1.
        close_console(self.folder)
        record2 = open_console(self.folder, browser=False)
        snap2 = console_request(record2, "/api/state")
        self.assertFalse(snap2["sync"]["running"])
        self.assertEqual(snap2["sync"]["cert_sha256"], pin)
        self.assertEqual(snap2["sync"]["config"]["port"], port1)
        self.assertEqual(snap2["sync"]["devices"][0]["status"], "revoked")
        self.assertEqual(snap2["sync"]["exchange_grants"], [])
        self.assertEqual(snap2["sync"]["trip"]["paid_cents"], 8635 + 1723)

        console_request(record2, "/api/sync-start", {})
        snap2 = self._wait_idle(record2)
        self.assertTrue(snap2["sync"]["running"])
        self.assertEqual(snap2["sync"]["cert_sha256"], pin)
        self.assertEqual(snap2["sync"]["lan_port"], port1)
        st_rev2, res_rev2 = pinned_https_request(
            host,
            port1,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=lookup_raw,
            headers=auth_headers,
        )
        self.assertEqual(st_rev2, 403)
        self.assertEqual(res_rev2["error"], "device_revoked")

    @unittest.skipUnless(
        sync_backend_python() is not None,
        "backend .venv python not available for LAN sync subprocess",
    )
    def test_console_multi_trip_selection_scope_isolation_and_no_auto_transfer(self):
        """Multi-trip / multi-branch isolated selection, scope isolation, and no auto-transfer.

        Verifies end-to-end against real desktop console + HTTPS sync subprocess + reference client:
        1. Two fictional trips (北京三日游 + 杭州两日游) with 4 branches appear in console state.
        2. Device A authorized on 北京三日游 / 主方案 reads ONLY that branch; cross-trip is 403.
        3. Switching console target to 杭州两日游 / 西湖主方案 invalidates old pairing bundle,
           persists selection, and NEVER auto-transfers Device A's grant or pending outbound patch.
        4. Device B paired & authorized on 杭州两日游 / 西湖主方案 reads ONLY that branch, cannot
           write/lookup 北京三日游, and receives ZERO pending outbound patches from 北京三日游.
        5. Re-binding Device A to 杭州两日游 / 西溪备选 isolates Device A to 西溪备选 only:
           its old pending expense.create/receipt.lookup for 北京三日游 is 403 and its old pending
           outbound expense.patch from 北京三日游 is NOT delivered or confirmable.
        6. Selected target persists across service restart and full console close/reopen.
        """
        backend_py = sync_backend_python()
        assert backend_py is not None
        handoff_script = (
            Path(__file__).resolve().parents[2] / "backend" / "scripts" / "exchange_trip_handoff.py"
        )

        record = open_console(self.folder, browser=False)
        console_request(record, "/api/sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        sync = snap["sync"]
        host = sync["lan_host"]
        port = sync["lan_port"]
        pin = sync["cert_sha256"]
        trip_db = self.folder / "lan-sync" / "trip" / "travel.sqlite"

        # Seed deterministic 2nd fictional trip (杭州两日游: 西湖主方案 + 西溪备选).
        seeded = subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "add-second-fictional-trip",
                "--database",
                str(trip_db),
            ],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        seed_info = json.loads(seeded.stdout)
        self.assertTrue(seed_info["ok"])
        hz = seed_info["second_trip"]
        hz_travel_id = hz["travel_id"]
        hz_main_branch_id = hz["main_branch_id"]
        hz_fork_branch_id = hz["fork_branch_id"]

        # Console state lists 2 trips & 4 branches; default selection stays on 北京三日游 / 主方案.
        snap = console_request(record, "/api/state")
        avail = snap["sync"]["available_trips"]
        self.assertEqual(len(avail), 2)
        self.assertEqual(sum(len(t["branches"]) for t in avail), 4)
        bj_trip = snap["sync"]["trip"]
        bj_travel_id = bj_trip["travel_id"]
        bj_main_branch_id = bj_trip["branch_id"]
        dataset_id = bj_trip["dataset_id"]
        self.assertEqual(bj_trip["title"], "北京三日游")
        self.assertEqual(bj_trip["branch_title"], "主方案")

        def pair_device(device_id: str, device_name: str, pairing_bundle: dict) -> dict[str, str]:
            nonce = secrets.token_hex(12)
            st_req, req = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": pairing_bundle["pairing_session_id"],
                    "pairing_code": pairing_bundle["pairing_code"],
                    "device_id": device_id,
                    "device_name": device_name,
                    "client_nonce": nonce,
                },
            )
            self.assertEqual(st_req, 200)
            sas = compute_sas_code(
                pairing_code=pairing_bundle["pairing_code"],
                cert_sha256=pin,
                pairing_session_id=pairing_bundle["pairing_session_id"],
                device_id=device_id,
                client_nonce=nonce,
                server_nonce=req["server_nonce"],
            )
            console_request(
                record,
                "/api/sync-approve",
                {"request_id": req["request_id"], "sas_code": sas},
            )
            st_approve = self._wait_idle(record)
            self.assertIsNone(st_approve["error"])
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
            self.assertEqual(st_done, 200)
            return {
                "Authorization": f"Bearer {done['device_token']}",
                "X-Device-Id": device_id,
            }

        # 1. Pair Device A on 北京三日游 / 主方案 and explicitly authorize with both read snapshots.
        expected_trip_keys = {
            "title",
            "dataset_id",
            "travel_id",
            "branch_id",
            "current_revision_id",
        }
        pairing_bj = snap["sync"]["pairing"]
        self.assertEqual(pairing_bj["trip"]["travel_id"], bj_travel_id)
        self.assertEqual(pairing_bj["trip"]["branch_id"], bj_main_branch_id)
        self.assertEqual(set(pairing_bj["trip"].keys()), expected_trip_keys)
        self.assertEqual(
            set(json.loads(snap["sync"]["pairing_json"])["trip"].keys()),
            expected_trip_keys,
        )
        dev_a_id = "paired-multi-dev-a"
        biz_a_id = "biz-multi-phone-a"
        headers_a = pair_device(dev_a_id, "Multi Trip Phone A", pairing_bj)

        # Before trip authorization, GET /exchange/scope returns 403 exchange_not_authorized.
        st_a_sc_pre, res_a_sc_pre = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc_pre, 403)
        self.assertEqual(res_a_sc_pre, {"ok": False, "error": "exchange_not_authorized"})

        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": dev_a_id,
                "source_device_id": biz_a_id,
                "travel_id": bj_travel_id,
                "branch_id": bj_main_branch_id,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])

        # After auth, GET /exchange/scope returns 北京三日游 / 主方案 and exact permissions.
        st_a_sc, res_a_sc = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc, 200)
        self.assertEqual(res_a_sc["access_mode"], "read_only")
        self.assertEqual(res_a_sc["scope"]["dataset_id"], dataset_id)
        self.assertEqual(res_a_sc["scope"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_sc["scope"]["travel_title"], "北京三日游")
        self.assertEqual(res_a_sc["scope"]["branch_id"], bj_main_branch_id)
        self.assertEqual(res_a_sc["scope"]["branch_title"], "主方案")
        self.assertEqual(res_a_sc["scope"]["source_device_id"], biz_a_id)
        self.assertEqual(
            res_a_sc["scope"]["permissions"],
            {
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        bj_scope_sha = res_a_sc["scope"]["scope_sha256"]

        # Also check v2 scope returns monotonic grant_version and stays stable across target switch.
        st_a_sc2, res_a_sc2 = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        self.assertEqual(st_a_sc2, 200)
        self.assertEqual(res_a_sc2["contract_version"], "0.1.0-candidate.2")
        bj_grant_version = res_a_sc2["scope"]["grant_version"]
        self.assertTrue(bj_grant_version.startswith("gv-"))

        # Device A reads ONLY 北京三日游 / 主方案.
        st_a_exp, res_a_exp = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_exp, 200)
        self.assertEqual(res_a_exp["snapshot"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_exp["snapshot"]["branch_id"], bj_main_branch_id)
        self.assertEqual(res_a_exp["snapshot"]["ledger_summary"]["paid_cents"], 8635)

        st_a_it, res_a_it = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_it, 200)
        self.assertEqual(res_a_it["snapshot"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_it["snapshot"]["branch_id"], bj_main_branch_id)
        self.assertEqual([d["day"] for d in res_a_it["snapshot"]["days"]], [1, 2, 3])

        # Device A submits one expense on 北京三日游 / 主方案, then desktop edits it to enqueue
        # a REAL pending outbound expense.patch for Device A on 北京三日游 / 主方案.
        bj_create_raw = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_a_id,
                    "operation_id": "op-multi-bj-1",
                },
                "target": {
                    "travel_id": bj_travel_id,
                    "branch_id": bj_main_branch_id,
                    "entity_id": "bj-metro-multi-1",
                },
                "expected_revision_id": bj_trip["head_revision_id"],
                "payload": {
                    "title": "北京地铁",
                    "amount_cents": 1723,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "transport",
                    "day": None,
                    "activity_id": None,
                    "notes": "多旅范围实测",
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_ac, res_ac = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=bj_create_raw,
            headers=headers_a,
        )
        self.assertEqual(st_ac, 200)
        bj_v_created = res_ac["receipt"]["result_revision_id"]

        edited = subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "edit-expense",
                "--database",
                str(trip_db),
                "--version-id",
                bj_v_created,
                "--expense-id",
                "bj-metro-multi-1",
                "--amount",
                "21.50",
            ],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        edit_info = json.loads(edited.stdout)
        self.assertTrue(edit_info["ok"])

        # Cross-trip write attempt from Device A targeting 杭州两日游 MUST be 403 unauthorized.
        hz_cross_create_raw = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_a_id,
                    "operation_id": "op-multi-cross-1",
                },
                "target": {
                    "travel_id": hz_travel_id,
                    "branch_id": hz_main_branch_id,
                    "entity_id": "hz-cross-1",
                },
                "expected_revision_id": hz["main_revision_id"],
                "payload": {
                    "title": "跨旅越权测试",
                    "amount_cents": 500,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "other",
                    "day": None,
                    "activity_id": None,
                    "notes": None,
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_cross, res_cross = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=hz_cross_create_raw,
            headers=headers_a,
        )
        self.assertEqual(st_cross, 403)
        self.assertEqual(res_cross["error"], "unauthorized")

        # Invalid/mismatched target selection and authorization are cleanly rejected.
        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_travel_id, "branch_id": bj_main_branch_id},
        )
        snap_bad = self._wait_idle(record)
        self.assertIn("不存在于当前隔离副本中", snap_bad["error"] or "")

        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": dev_a_id,
                "source_device_id": biz_a_id,
                "travel_id": hz_travel_id,
                "branch_id": bj_main_branch_id,
            },
        )
        snap_bad_auth = self._wait_idle(record)
        self.assertIn("不存在或已不可用", snap_bad_auth["error"] or "")

        # 2. Switch console target to 杭州两日游 / 西湖主方案.
        #    Old pairing bundle MUST be invalidated; Device A's grant MUST NOT auto-transfer!
        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_travel_id, "branch_id": hz_main_branch_id},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertIsNone(snap["sync"]["pairing"])
        self.assertEqual(snap["sync"]["trip"]["travel_id"], hz_travel_id)
        self.assertEqual(snap["sync"]["trip"]["branch_id"], hz_main_branch_id)
        self.assertEqual(snap["sync"]["trip"]["title"], "杭州两日游")
        self.assertEqual(snap["sync"]["trip"]["branch_title"], "西湖主方案")
        self.assertEqual(snap["sync"]["trip"]["paid_cents"], 15000)
        self.assertEqual(snap["sync"]["trip"]["day_count"], 2)

        # Device A's existing grant STILL points to 北京三日游 / 主方案, and Device A STILL reads
        # 北京三日游 / 主方案 (including GET /exchange/scope!) and still sees its pending patch!
        grant_a = snap["sync"]["exchange_grants"][0]
        self.assertEqual(grant_a["travel_id"], bj_travel_id)
        self.assertEqual(grant_a["branch_id"], bj_main_branch_id)
        self.assertEqual(grant_a["travel_title"], "北京三日游")
        self.assertEqual(grant_a["branch_title"], "主方案")

        st_a_sc_sw, res_a_sc_sw = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc_sw, 200)
        self.assertEqual(res_a_sc_sw["scope"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_sc_sw["scope"]["branch_id"], bj_main_branch_id)
        self.assertEqual(res_a_sc_sw["scope"]["scope_sha256"], bj_scope_sha)

        # Target selection switch on console MUST NOT change Device A's grant_version.
        st_a_sc2_sw, res_a_sc2_sw = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        self.assertEqual(st_a_sc2_sw, 200)
        self.assertEqual(res_a_sc2_sw["scope"]["grant_version"], bj_grant_version)

        st_a_after_sw, res_a_after_sw = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_after_sw, 200)
        self.assertEqual(res_a_after_sw["snapshot"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_after_sw["snapshot"]["branch_id"], bj_main_branch_id)

        st_a_pull_bj, res_a_pull_bj = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=headers_a,
        )
        self.assertEqual(st_a_pull_bj, 200)
        self.assertEqual(len(res_a_pull_bj["items"]), 1)
        bj_outbound_item = res_a_pull_bj["items"][0]
        bj_outbound_cmd = json.loads(bj_outbound_item["raw_command_json"])
        self.assertEqual(bj_outbound_cmd["target"]["travel_id"], bj_travel_id)
        self.assertEqual(bj_outbound_cmd["target"]["branch_id"], bj_main_branch_id)
        # Deliberately leave this outbound patch UNCONFIRMED so we can test re-binding isolation!

        # 3. Open new pairing for 杭州两日游 / 西湖主方案, pair & authorize Device B.
        console_request(record, "/api/sync-open-pairing", {})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        pairing_hz = snap["sync"]["pairing"]
        self.assertEqual(pairing_hz["trip"]["travel_id"], hz_travel_id)
        self.assertEqual(pairing_hz["trip"]["branch_id"], hz_main_branch_id)
        self.assertEqual(pairing_hz["trip"]["title"], "杭州两日游")
        self.assertEqual(set(pairing_hz["trip"].keys()), expected_trip_keys)
        self.assertEqual(snap["sync"]["trip"]["branch_title"], "西湖主方案")

        dev_b_id = "paired-multi-dev-b"
        biz_b_id = "biz-multi-phone-b"
        headers_b = pair_device(dev_b_id, "Multi Trip Phone B", pairing_hz)
        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": dev_b_id,
                "source_device_id": biz_b_id,
                "travel_id": hz_travel_id,
                "branch_id": hz_main_branch_id,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])

        # Device B reads ONLY 杭州两日游 / 西湖主方案 (15000 cents, 2 days incl. empty Day 2,
        # zero 北京三日游 / zero 西溪备选 leakage).
        st_b_exp, res_b_exp = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=headers_b,
        )
        self.assertEqual(st_b_exp, 200)
        self.assertEqual(res_b_exp["snapshot"]["travel_id"], hz_travel_id)
        self.assertEqual(res_b_exp["snapshot"]["branch_id"], hz_main_branch_id)
        self.assertEqual(res_b_exp["snapshot"]["ledger_summary"]["paid_cents"], 15000)
        self.assertEqual(
            [e["id"] for e in res_b_exp["snapshot"]["expenses"]],
            ["hz-westlake-boat"],
        )

        st_b_it, res_b_it = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=headers_b,
        )
        self.assertEqual(st_b_it, 200)
        self.assertEqual(res_b_it["snapshot"]["travel_id"], hz_travel_id)
        self.assertEqual(res_b_it["snapshot"]["branch_id"], hz_main_branch_id)
        self.assertEqual([d["day"] for d in res_b_it["snapshot"]["days"]], [1, 2])
        self.assertEqual(res_b_it["snapshot"]["days"][1]["activities"], [])

        # Device B cannot write to 北京三日游 and pulls ZERO pending outbound patches.
        st_b_cross, res_b_cross = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=bj_create_raw.replace(biz_a_id.encode(), biz_b_id.encode()),
            headers=headers_b,
        )
        self.assertEqual(st_b_cross, 403)
        self.assertEqual(res_b_cross["error"], "unauthorized")

        st_b_pull, res_b_pull = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=headers_b,
        )
        self.assertEqual(st_b_pull, 200)
        self.assertEqual(res_b_pull["items"], [])

        # 4. Switch target to 杭州两日游 / 西溪备选 and explicitly re-bind Device A.
        #    Verify old pending mobile ops & old pending desktop outbound patches from 北京三日游
        #    are NEVER misdelivered or accepted under the new target!
        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_travel_id, "branch_id": hz_fork_branch_id},
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        self.assertEqual(snap["sync"]["trip"]["branch_title"], "西溪备选")

        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": dev_a_id,
                "source_device_id": biz_a_id,
                "travel_id": hz_travel_id,
                "branch_id": hz_fork_branch_id,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])

        # Device A now reads ONLY 杭州两日游 / 西溪备选 (4200 cents, 1 day) and GET /exchange/scope
        # reflects the explicitly rebound target!
        st_a_sc_fork, res_a_sc_fork = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc_fork, 200)
        self.assertEqual(res_a_sc_fork["scope"]["travel_id"], hz_travel_id)
        self.assertEqual(res_a_sc_fork["scope"]["travel_title"], "杭州两日游")
        self.assertEqual(res_a_sc_fork["scope"]["branch_id"], hz_fork_branch_id)
        self.assertEqual(res_a_sc_fork["scope"]["branch_title"], "西溪备选")
        hz_fork_scope_sha = res_a_sc_fork["scope"]["scope_sha256"]
        self.assertNotEqual(hz_fork_scope_sha, bj_scope_sha)

        # Explicit re-bind advances grant_version; stale bj_grant_version is rejected with 409!
        st_a_sc2_fork, res_a_sc2_fork = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        self.assertEqual(st_a_sc2_fork, 200)
        hz_fork_grant_version = res_a_sc2_fork["scope"]["grant_version"]
        self.assertNotEqual(hz_fork_grant_version, bj_grant_version)
        st_a_stale_snap, res_a_stale_snap = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Grant-Version": bj_grant_version},
        )
        self.assertEqual(st_a_stale_snap, 409)
        self.assertEqual(res_a_stale_snap, {"ok": False, "error": "grant_version_mismatch"})
        st_a_fork, res_a_fork = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_fork, 200)
        self.assertEqual(res_a_fork["snapshot"]["travel_id"], hz_travel_id)
        self.assertEqual(res_a_fork["snapshot"]["branch_id"], hz_fork_branch_id)
        self.assertEqual(res_a_fork["snapshot"]["ledger_summary"]["paid_cents"], 4200)
        self.assertEqual(
            [e["id"] for e in res_a_fork["snapshot"]["expenses"]],
            ["hz-xixi-tea"],
        )

        st_a_fork_it, res_a_fork_it = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/itinerary-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_fork_it, 200)
        self.assertEqual([d["day"] for d in res_a_fork_it["snapshot"]["days"]], [1])

        # Device A's OLD pending mobile create & receipt lookup for 北京三日游 are rejected (403)!
        bj_old_pending_create = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_a_id,
                    "operation_id": "op-multi-bj-queued-before-rebind",
                },
                "target": {
                    "travel_id": bj_travel_id,
                    "branch_id": bj_main_branch_id,
                    "entity_id": "bj-queued-1",
                },
                "expected_revision_id": bj_v_created,
                "payload": {
                    "title": "旧待发北京消费",
                    "amount_cents": 990,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "food",
                    "day": None,
                    "activity_id": None,
                    "notes": None,
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_old_c, res_old_c = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=bj_old_pending_create,
            headers=headers_a,
        )
        self.assertEqual(st_old_c, 403)
        self.assertEqual(res_old_c["error"], "unauthorized")

        bj_old_lookup = json.dumps(
            {
                "profile": "p1-host-query-1",
                "kind": "receipt.lookup",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_a_id,
                    "operation_id": "op-multi-bj-1",
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_old_l, res_old_l = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/receipt-lookup",
            expected_cert_sha256=pin,
            raw_body=bj_old_lookup,
            headers=headers_a,
        )
        self.assertEqual(st_old_l, 403)
        self.assertEqual(res_old_l["error"], "unauthorized")

        # Device A's OLD pending outbound patch from 北京三日游 MUST NOT be pulled or confirmable!
        st_a_pull_fork, res_a_pull_fork = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=headers_a,
        )
        self.assertEqual(st_a_pull_fork, 200)
        self.assertEqual(res_a_pull_fork["items"], [])

        st_a_confirm_old, res_a_confirm_old = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/confirm",
            expected_cert_sha256=pin,
            body={
                "ok": True,
                "receipt": {
                    "operation": {
                        "dataset_id": bj_outbound_item["dataset_id"],
                        "source_device_id": bj_outbound_item["source_device_id"],
                        "operation_id": bj_outbound_item["operation_id"],
                    }
                },
            },
            headers=headers_a,
        )
        self.assertEqual(st_a_confirm_old, 403)
        self.assertEqual(res_a_confirm_old["error"], "unauthorized")

        # 5. Selected target persists across sync service restart AND full console reopen.
        console_request(record, "/api/sync-stop", {})
        self._wait_idle(record)
        close_console(self.folder)
        record2 = open_console(self.folder, browser=False)
        snap2 = console_request(record2, "/api/state")
        self.assertEqual(snap2["sync"]["trip"]["travel_id"], hz_travel_id)
        self.assertEqual(snap2["sync"]["trip"]["branch_id"], hz_fork_branch_id)
        self.assertEqual(snap2["sync"]["trip"]["branch_title"], "西溪备选")
        console_request(record2, "/api/sync-start", {})
        snap2 = self._wait_idle(record2)
        self.assertIsNone(snap2["error"])
        self.assertEqual(snap2["sync"]["pairing"]["trip"]["travel_id"], hz_travel_id)
        self.assertEqual(snap2["sync"]["pairing"]["trip"]["branch_id"], hz_fork_branch_id)
        self.assertEqual(set(snap2["sync"]["pairing"]["trip"].keys()), expected_trip_keys)

        # After console reopen + service restart, Device A's GET /exchange/scope stays identical.
        st_a_sc_re, res_a_sc_re = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc_re, 200)
        self.assertEqual(res_a_sc_re["scope"]["scope_sha256"], hz_fork_scope_sha)
        self.assertEqual(res_a_sc_re["scope"]["travel_title"], "杭州两日游")
        self.assertEqual(res_a_sc_re["scope"]["branch_title"], "西溪备选")

        # Persisted grant_version survives console reopen + service restart; old version stays 409.
        st_a_sc2_re, res_a_sc2_re = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        self.assertEqual(st_a_sc2_re, 200)
        self.assertEqual(res_a_sc2_re["scope"]["grant_version"], hz_fork_grant_version)
        st_a_re_ok, _ = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Grant-Version": hz_fork_grant_version},
        )
        self.assertEqual(st_a_re_ok, 200)
        st_a_re_stale, res_a_re_stale = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers={**headers_a, "X-Exchange-Grant-Version": bj_grant_version},
        )
        self.assertEqual(st_a_re_stale, 409)
        self.assertEqual(res_a_re_stale, {"ok": False, "error": "grant_version_mismatch"})

    @unittest.skipUnless(
        sync_backend_python() is not None,
        "backend .venv python not available for LAN sync subprocess",
    )
    def test_console_unavailable_selected_target_blocks_substitute_pairing_and_preserves_grants(
        self,
    ):
        """Archived trip or unavailable branch must never silently fall back to another target.

        Verifies both branch removal and trip archival (including across full console reopen):
        1. Prompt re-selection (`target_unavailable=True`, `target_error` set, `trip=None`).
        2. Stop generating substitute pairing bundles (`pairing=None`, `sync-open-pairing` rejected,
           reopen + `sync-start` does NOT generate a substitute pairing bundle).
        3. Reject authorization requests missing an explicit valid target (`sync-authorize` without
           `travel_id`/`branch_id` or pointing to the unavailable target).
        4. Preserve existing grants and pending outbound patches across full console reopen.
        5. Explicitly re-selecting an available trip/branch restores normal 5-field pairing.
        """
        backend_py = sync_backend_python()
        assert backend_py is not None
        handoff_script = (
            Path(__file__).resolve().parents[2] / "backend" / "scripts" / "exchange_trip_handoff.py"
        )
        expected_trip_keys = {
            "title",
            "dataset_id",
            "travel_id",
            "branch_id",
            "current_revision_id",
        }

        record = open_console(self.folder, browser=False)
        console_request(record, "/api/sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        sync = snap["sync"]
        host = sync["lan_host"]
        port = sync["lan_port"]
        pin = sync["cert_sha256"]
        trip_db = self.folder / "lan-sync" / "trip" / "travel.sqlite"

        # Seed second fictional trip (杭州两日游: 西湖主方案 + 西溪备选).
        seeded = subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "add-second-fictional-trip",
                "--database",
                str(trip_db),
            ],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        hz = json.loads(seeded.stdout)["second_trip"]
        hz_travel_id = hz["travel_id"]
        hz_main_branch_id = hz["main_branch_id"]
        hz_fork_branch_id = hz["fork_branch_id"]

        snap = console_request(record, "/api/state")
        bj_trip = snap["sync"]["trip"]
        bj_travel_id = bj_trip["travel_id"]
        bj_main_branch_id = bj_trip["branch_id"]
        dataset_id = bj_trip["dataset_id"]

        # Pair & authorize Device A on 北京三日游 / 主方案, and enqueue a pending outbound patch.
        pairing_bj = snap["sync"]["pairing"]
        self.assertEqual(set(pairing_bj["trip"].keys()), expected_trip_keys)
        dev_a_id = "paired-unavail-dev-a"
        biz_a_id = "biz-unavail-phone-a"
        nonce = secrets.token_hex(12)
        st_req, req = pinned_https_request(
            host,
            port,
            "POST",
            "/pair/request",
            expected_cert_sha256=pin,
            body={
                "pairing_session_id": pairing_bj["pairing_session_id"],
                "pairing_code": pairing_bj["pairing_code"],
                "device_id": dev_a_id,
                "device_name": "Unavailable Target Phone A",
                "client_nonce": nonce,
            },
        )
        self.assertEqual(st_req, 200)
        sas = compute_sas_code(
            pairing_code=pairing_bj["pairing_code"],
            cert_sha256=pin,
            pairing_session_id=pairing_bj["pairing_session_id"],
            device_id=dev_a_id,
            client_nonce=nonce,
            server_nonce=req["server_nonce"],
        )
        console_request(
            record, "/api/sync-approve", {"request_id": req["request_id"], "sas_code": sas}
        )
        self.assertIsNone(self._wait_idle(record)["error"])
        st_done, done = pinned_https_request(
            host,
            port,
            "POST",
            "/pair/complete",
            expected_cert_sha256=pin,
            body={
                "request_id": req["request_id"],
                "device_id": dev_a_id,
                "client_nonce": nonce,
                "sas_code": sas,
            },
        )
        self.assertEqual(st_done, 200)
        headers_a = {
            "Authorization": f"Bearer {done['device_token']}",
            "X-Device-Id": dev_a_id,
        }
        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": dev_a_id,
                "source_device_id": biz_a_id,
                "travel_id": bj_travel_id,
                "branch_id": bj_main_branch_id,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        self.assertIsNone(self._wait_idle(record)["error"])

        create_raw = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_a_id,
                    "operation_id": "op-unavail-bj-1",
                },
                "target": {
                    "travel_id": bj_travel_id,
                    "branch_id": bj_main_branch_id,
                    "entity_id": "bj-unavail-metro-1",
                },
                "expected_revision_id": bj_trip["head_revision_id"],
                "payload": {
                    "title": "北京地铁",
                    "amount_cents": 1723,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "transport",
                    "day": None,
                    "activity_id": None,
                    "notes": "归档失效保护实测",
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_ac, res_ac = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=create_raw,
            headers=headers_a,
        )
        self.assertEqual(st_ac, 200)
        bj_v_created = res_ac["receipt"]["result_revision_id"]

        subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "edit-expense",
                "--database",
                str(trip_db),
                "--version-id",
                bj_v_created,
                "--expense-id",
                "bj-unavail-metro-1",
                "--amount",
                "21.50",
            ],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )

        # Case 1: Explicitly select 杭州两日游 / 西溪备选, open pairing, then make that branch
        # unavailable (delete its branch/version rows in isolated DB).
        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_travel_id, "branch_id": hz_fork_branch_id},
        )
        self.assertIsNone(self._wait_idle(record)["error"])
        console_request(record, "/api/sync-open-pairing", {})
        snap_fork_ok = self._wait_idle(record)
        self.assertIsNone(snap_fork_ok["error"])
        self.assertIsNotNone(snap_fork_ok["sync"]["pairing"])

        with closing(sqlite3.connect(trip_db)) as db:
            db.execute(
                "DELETE FROM plans WHERE version_id IN "
                "(SELECT id FROM versions WHERE branch_id = ?)",
                (hz_fork_branch_id,),
            )
            db.execute("DELETE FROM versions WHERE branch_id = ?", (hz_fork_branch_id,))
            db.execute("DELETE FROM branches WHERE id = ?", (hz_fork_branch_id,))
            db.commit()

        snap_br_dead = console_request(record, "/api/state")
        self.assertTrue(snap_br_dead["sync"]["target_unavailable"])
        self.assertIn("重新选择", snap_br_dead["sync"]["target_error"] or "")
        self.assertIsNone(snap_br_dead["sync"]["trip"])
        self.assertIsNone(snap_br_dead["sync"]["pairing"])
        self.assertIsNone(snap_br_dead["sync"]["pairing_json"])
        self.assertEqual(len(snap_br_dead["sync"]["exchange_grants"]), 1)
        self.assertEqual(snap_br_dead["sync"]["exchange_grants"][0]["travel_id"], bj_travel_id)

        # open-pairing and missing-target authorize MUST both be rejected (no silent fallback!).
        console_request(record, "/api/sync-open-pairing", {})
        snap_op_rej = self._wait_idle(record)
        self.assertIn("重新选择", snap_op_rej["error"] or "")
        self.assertIsNone(snap_op_rej["sync"]["pairing"])

        console_request(
            record,
            "/api/sync-authorize",
            {"device_id": dev_a_id, "source_device_id": biz_a_id},
        )
        snap_auth_rej = self._wait_idle(record)
        self.assertIn("重新选择", snap_auth_rej["error"] or "")
        self.assertEqual(snap_auth_rej["sync"]["exchange_grants"][0]["travel_id"], bj_travel_id)

        # Case 2: Explicitly select 杭州两日游 / 西湖主方案, then archive 杭州两日游 (archived = 1).
        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_travel_id, "branch_id": hz_main_branch_id},
        )
        self.assertIsNone(self._wait_idle(record)["error"])
        console_request(record, "/api/sync-open-pairing", {})
        self.assertIsNone(self._wait_idle(record)["error"])

        with closing(sqlite3.connect(trip_db)) as db:
            db.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (hz_travel_id,))
            db.commit()

        snap_arch = console_request(record, "/api/state")
        self.assertTrue(snap_arch["sync"]["target_unavailable"])
        self.assertIn("已归档", snap_arch["sync"]["target_error"] or "")
        self.assertIn("重新选择", snap_arch["sync"]["target_error"] or "")
        self.assertIsNone(snap_arch["sync"]["trip"])
        self.assertIsNone(snap_arch["sync"]["pairing"])
        self.assertIsNone(snap_arch["sync"]["pairing_json"])

        console_request(record, "/api/sync-open-pairing", {})
        snap_arch_op = self._wait_idle(record)
        self.assertIn("已归档", snap_arch_op["error"] or "")
        self.assertIsNone(snap_arch_op["sync"]["pairing"])

        console_request(
            record,
            "/api/sync-authorize",
            {"device_id": dev_a_id, "source_device_id": biz_a_id},
        )
        snap_arch_auth = self._wait_idle(record)
        self.assertIn("已归档", snap_arch_auth["error"] or "")

        # Close and reopen the entire console: unavailable target MUST persist, NO substitute
        # pairing bundle on sync-start, missing-target authorize STILL rejected, AND existing
        # Device A grant + pending outbound patch remain completely preserved and functional!
        close_console(self.folder)
        record2 = open_console(self.folder, browser=False)
        snap_re = console_request(record2, "/api/state")
        self.assertFalse(snap_re["sync"]["running"])
        self.assertTrue(snap_re["sync"]["target_unavailable"])
        self.assertIn("已归档", snap_re["sync"]["target_error"] or "")
        self.assertIsNone(snap_re["sync"]["trip"])
        self.assertIsNone(snap_re["sync"]["pairing"])
        self.assertEqual(len(snap_re["sync"]["exchange_grants"]), 1)
        self.assertEqual(snap_re["sync"]["exchange_grants"][0]["travel_id"], bj_travel_id)
        self.assertEqual(snap_re["sync"]["exchange_grants"][0]["branch_id"], bj_main_branch_id)

        console_request(record2, "/api/sync-start", {})
        snap_re_start = self._wait_idle(record2)
        self.assertIsNone(snap_re_start["error"])
        self.assertTrue(snap_re_start["sync"]["running"])
        self.assertEqual(snap_re_start["sync"]["lan_port"], port)
        self.assertEqual(snap_re_start["sync"]["cert_sha256"], pin)
        self.assertTrue(snap_re_start["sync"]["target_unavailable"])
        self.assertIsNone(snap_re_start["sync"]["trip"])
        self.assertIsNone(snap_re_start["sync"]["pairing"])
        self.assertIsNone(snap_re_start["sync"]["pairing_json"])

        console_request(record2, "/api/sync-open-pairing", {})
        self.assertIn("已归档", self._wait_idle(record2)["error"] or "")
        console_request(
            record2,
            "/api/sync-authorize",
            {"device_id": dev_a_id, "source_device_id": biz_a_id},
        )
        self.assertIn("已归档", self._wait_idle(record2)["error"] or "")

        # Device A's existing grant, GET /exchange/scope, and pending outbound patch STILL work!
        st_a_sc_ok, res_a_sc_ok = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_sc_ok, 200)
        self.assertEqual(res_a_sc_ok["scope"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_sc_ok["scope"]["travel_title"], "北京三日游")
        self.assertEqual(res_a_sc_ok["scope"]["branch_id"], bj_main_branch_id)
        self.assertEqual(res_a_sc_ok["scope"]["branch_title"], "主方案")

        st_a_exp, res_a_exp = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/expense-snapshot",
            expected_cert_sha256=pin,
            headers=headers_a,
        )
        self.assertEqual(st_a_exp, 200)
        self.assertEqual(res_a_exp["snapshot"]["travel_id"], bj_travel_id)
        self.assertEqual(res_a_exp["snapshot"]["ledger_summary"]["paid_cents"], 8635 + 2150)

        st_a_pull, res_a_pull = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin,
            raw_body=b"{}",
            headers=headers_a,
        )
        self.assertEqual(st_a_pull, 200)
        self.assertEqual(len(res_a_pull["items"]), 1)
        self.assertEqual(res_a_pull["items"][0]["entity_id"], "bj-unavail-metro-1")

        # Explicitly re-selecting 北京三日游 / 主方案 clears the block & restores 5-field pairing.
        console_request(
            record2,
            "/api/sync-select-target",
            {"travel_id": bj_travel_id, "branch_id": bj_main_branch_id},
        )
        snap_rec = self._wait_idle(record2)
        self.assertIsNone(snap_rec["error"])
        self.assertFalse(snap_rec["sync"]["target_unavailable"])
        self.assertEqual(snap_rec["sync"]["trip"]["travel_id"], bj_travel_id)

        console_request(record2, "/api/sync-open-pairing", {})
        snap_rec_pair = self._wait_idle(record2)
        self.assertIsNone(snap_rec_pair["error"])
        self.assertIsNotNone(snap_rec_pair["sync"]["pairing"])
        self.assertEqual(set(snap_rec_pair["sync"]["pairing"]["trip"].keys()), expected_trip_keys)
        self.assertEqual(
            set(json.loads(snap_rec_pair["sync"]["pairing_json"])["trip"].keys()),
            expected_trip_keys,
        )

    @unittest.skipUnless(
        sync_backend_python() is not None,
        "backend .venv python not available for LAN sync subprocess",
    )
    def test_console_stop_restart_drains_or_rolls_back_paused_tx_before_releasing_lock(self):
        """Verify real manager stop/restart ordering with a pre-commit paused business tx.

        Covers both outcomes from the real desktop console (/api/sync-start & /api/sync-stop):
        - Case A (cancel & confirmed rollback): expense.create pauses before COMMIT, caller
          gets 504 exchange_timeout, manager stops service -> listeners close while server.lock
          remains held -> concurrent restart attempt fails with state_dir_already_locked ->
          drain timeout cancels task & confirms SQLite ROLLBACK -> event loop closes ->
          server.lock released -> manager restart acquires lock AFTER release on same port ->
          ledger has zero rolled-back expense & outbound queue remains intact.
        - Case B (commit within drain window): expense.create pauses before COMMIT, caller
          gets 504 exchange_timeout, manager stops service -> listeners close while server.lock
          remains held -> concurrent restart attempt fails with state_dir_already_locked ->
          pause released before drain timeout -> task commits cleanly -> event loop closes ->
          server.lock released -> manager restart acquires lock AFTER release on same port ->
          ledger & receipt-lookup reflect committed expense & outbound queue remains intact.
        """
        backend_py = sync_backend_python()
        assert backend_py is not None
        handoff_script = (
            Path(__file__).resolve().parents[2] / "backend" / "scripts" / "exchange_trip_handoff.py"
        )
        pause_dir = prepare(self.folder / "pause-gate")
        pairing_dir = self.folder / "lan-sync" / "pairing-state"
        log_path = self.folder / "lan-sync" / "sync.log"
        trip_db = self.folder / "lan-sync" / "trip" / "travel.sqlite"

        def parse_log_events() -> list[dict]:
            if not log_path.is_file():
                return []
            events: list[dict] = []
            for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and "event" in obj:
                    events.append(obj)
            return events

        def read_branch_state(branch_id: str) -> tuple[str, list[dict], list[dict]]:
            with closing(sqlite3.connect(trip_db)) as db:
                db.row_factory = sqlite3.Row
                head = db.execute(
                    "SELECT v.id, p.itinerary FROM versions v "
                    "JOIN plans p ON p.version_id = v.id "
                    "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                    (branch_id,),
                ).fetchone()
                assert head is not None
                expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
                outbound = [
                    dict(r)
                    for r in db.execute(
                        "SELECT operation_id, entity_id, delivery_state "
                        "FROM exchange_outbound_operations WHERE branch_id = ? "
                        "ORDER BY created_at, operation_id",
                        (branch_id,),
                    ).fetchall()
                ]
                return str(head["id"]), expenses, outbound

        def make_create_bytes(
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
                        "notes": "shutdown-order-test",
                        "receipt_ids": [],
                        "allow_shared_receipts": False,
                        "budget_item_id": None,
                        "settles_budget": False,
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8")

        def make_lookup_bytes(
            *, dataset_id: str, source_device_id: str, operation_id: str
        ) -> bytes:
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

        test_env = {
            "TRAVELFLOW_TEST_EXCHANGE_PAUSE_DIR": str(pause_dir),
            "TRAVELFLOW_LAN_EXCHANGE_OP_TIMEOUT": "0.4",
            "TRAVELFLOW_LAN_SHUTDOWN_DRAIN_TIMEOUT": "1.6",
        }
        with patch.dict(os.environ, test_env):
            record = open_console(self.folder, browser=False)
            console_request(record, "/api/sync-start", {"bind_host": "127.0.0.1", "port": 0})
            snap = self._wait_idle(record)
            self.assertIsNone(snap["error"])
            sync = snap["sync"]
            host = sync["lan_host"]
            port = sync["lan_port"]
            pin = sync["cert_sha256"]
            trip = sync["trip"]
            dataset_id = trip["dataset_id"]
            travel_id = trip["travel_id"]
            branch_id = trip["branch_id"]
            pairing = sync["pairing"]

            # Pair and authorize device on the isolated fictional trip.
            paired_id = "paired-shutdown-phone-1"
            biz_id = "biz-shutdown-phone-1"
            nonce = secrets.token_hex(12)
            st_req, req = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": pairing["pairing_session_id"],
                    "pairing_code": pairing["pairing_code"],
                    "device_id": paired_id,
                    "device_name": "Shutdown Test Phone",
                    "client_nonce": nonce,
                },
            )
            self.assertEqual(st_req, 200)
            sas = compute_sas_code(
                pairing_code=pairing["pairing_code"],
                cert_sha256=pin,
                pairing_session_id=pairing["pairing_session_id"],
                device_id=paired_id,
                client_nonce=nonce,
                server_nonce=req["server_nonce"],
            )
            console_request(
                record, "/api/sync-approve", {"request_id": req["request_id"], "sas_code": sas}
            )
            self.assertIsNone(self._wait_idle(record)["error"])
            st_done, done = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/complete",
                expected_cert_sha256=pin,
                body={
                    "request_id": req["request_id"],
                    "device_id": paired_id,
                    "client_nonce": nonce,
                    "sas_code": sas,
                },
            )
            self.assertEqual(st_done, 200)
            auth_headers = {
                "Authorization": f"Bearer {done['device_token']}",
                "X-Device-Id": paired_id,
            }
            console_request(
                record,
                "/api/sync-authorize",
                {
                    "device_id": paired_id,
                    "source_device_id": biz_id,
                    "travel_id": travel_id,
                    "branch_id": branch_id,
                    "can_read_expense_snapshot": True,
                },
            )
            self.assertIsNone(self._wait_idle(record)["error"])

            # Seed 1 committed mobile expense + 1 desktop correction patch in the outbound queue.
            init_head_rev = trip["head_revision_id"]
            st_seed, res_seed = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=make_create_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-seed-metro-1",
                    travel_id=travel_id,
                    branch_id=branch_id,
                    entity_id="exp-seed-metro-1",
                    expected_revision_id=init_head_rev,
                    title="机场快轨",
                    amount_cents=1723,
                ),
                headers=auth_headers,
            )
            self.assertEqual(st_seed, 200)
            seed_version_id = res_seed["receipt"]["result_revision_id"]
            edit_proc = subprocess.run(
                [
                    str(backend_py),
                    str(handoff_script),
                    "edit-expense",
                    "--database",
                    str(trip_db),
                    "--version-id",
                    seed_version_id,
                    "--expense-id",
                    "exp-seed-metro-1",
                    "--amount",
                    "21.50",
                ],
                capture_output=True,
                encoding="utf-8",
                check=True,
            )
            self.assertTrue(json.loads(edit_proc.stdout)["ok"])
            base_head, base_expenses, base_outbound = read_branch_state(branch_id)
            self.assertEqual(len(base_expenses), 2)
            self.assertEqual(len(base_outbound), 1)
            self.assertEqual(base_outbound[0]["delivery_state"], "unsent")

            def clear_pause_files() -> None:
                for name in (
                    "arm.json",
                    "entered.json",
                    "release.flag",
                    "cancelled.json",
                    "released.json",
                ):
                    (pause_dir / name).unlink(missing_ok=True)

            # --- Case A: pre-commit pause -> caller 504 -> manager stop -> cancel & rollback ---
            clear_pause_files()
            (pause_dir / "arm.json").write_text(
                json.dumps({"kind": "expense_create"}), encoding="utf-8"
            )
            st_to_a, res_to_a = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=make_create_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-stop-rollback-1",
                    travel_id=travel_id,
                    branch_id=branch_id,
                    entity_id="exp-stop-rollback-1",
                    expected_revision_id=base_head,
                    title="停服回滚测试消费",
                    amount_cents=4321,
                ),
                headers=auth_headers,
                timeout=5.0,
            )
            self.assertEqual(st_to_a, 504)
            self.assertEqual(res_to_a, {"ok": False, "error": "exchange_timeout"})
            self.assertTrue((pause_dir / "entered.json").is_file())
            old_pid_a = int(
                json.loads((pause_dir / "entered.json").read_text(encoding="utf-8"))["pid"]
            )

            # Trigger stop via real manager entry (/api/sync-stop).
            console_request(record, "/api/sync-stop", {})
            # Wait until listeners close (control.json unlinked) while paused tx is still draining.
            ctrl_deadline = time.monotonic() + 5.0
            while (pairing_dir / "control.json").exists() and time.monotonic() < ctrl_deadline:
                time.sleep(0.02)
            self.assertFalse((pairing_dir / "control.json").exists())

            # While old server is still draining the paused tx, server.lock MUST stay held:
            # 1) Manager stop is still busy; 2) Console /api/sync-start rejects with 409;
            # 3) A concurrent LanSyncManager.start() fails with state_dir_already_locked.
            mid_state = console_request(record, "/api/state")
            self.assertEqual(mid_state["busy"], "sync-stop")
            with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                console_request(record, "/api/sync-start", {})
            self.assertEqual(http_ctx.exception.code, 409)
            http_ctx.exception.close()
            with self.assertRaises(RuntimeError) as lock_ctx:
                LanSyncManager(self.folder).start()
            self.assertIn("已有正在运行的同步服务", str(lock_ctx.exception))

            # Let drain timeout expire -> task cancelled, SQLite ROLLBACK confirmed, loop closed,
            # server.lock released -> manager stop finishes cleanly.
            snap_stopped_a = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_stopped_a["error"])
            self.assertFalse(snap_stopped_a["sync"]["running"])
            self.assertTrue((pause_dir / "cancelled.json").is_file())

            # Restart via real manager entry (/api/sync-start) on the persisted port.
            console_request(record, "/api/sync-start", {})
            snap_restarted_a = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_restarted_a["error"])
            self.assertTrue(snap_restarted_a["sync"]["running"])
            self.assertEqual(snap_restarted_a["sync"]["lan_port"], port)
            self.assertEqual(snap_restarted_a["sync"]["cert_sha256"], pin)

            # Verify strict shutdown ordering, old task cancelled_rolled_back, and lock timing.
            events_a = parse_log_events()
            shutdowns_a = [
                e
                for e in events_a
                if e.get("event") == "pairing_server_shutdown" and e.get("pid") == old_pid_a
            ]
            self.assertEqual(len(shutdowns_a), 1)
            sd_a = shutdowns_a[0]
            self.assertEqual(
                sd_a["stage_order"],
                ["listeners_stopped", "tasks_drained", "loop_closed", "lock_released"],
            )
            st_a = sd_a["stages"]
            self.assertLessEqual(st_a["listeners_stopped"], st_a["tasks_drained"])
            self.assertLessEqual(st_a["tasks_drained"], st_a["loop_closed"])
            self.assertLessEqual(st_a["loop_closed"], st_a["lock_released"])
            self.assertIn("expense_create", sd_a["exchange"]["cancelled_rolled_back"])
            self.assertEqual(sd_a["exchange"]["inflight_remaining"], 0)
            self.assertFalse(sd_a["exchange"]["in_transaction"])

            acquired_after_a = [
                e
                for e in events_a
                if e.get("event") == "pairing_server_lock_acquired" and e.get("pid") != old_pid_a
            ]
            self.assertTrue(acquired_after_a)
            new_acq_a = acquired_after_a[-1]
            self.assertGreaterEqual(new_acq_a["ts"], st_a["lock_released"])

            # Verify ledger & outbound queue after Case A rollback + restart.
            head_a, expenses_a, outbound_a = read_branch_state(branch_id)
            self.assertEqual(head_a, base_head)
            self.assertEqual(len(expenses_a), 2)
            self.assertNotIn("exp-stop-rollback-1", {e["id"] for e in expenses_a})
            self.assertEqual(outbound_a, base_outbound)
            st_lk_a, res_lk_a = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=make_lookup_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-stop-rollback-1",
                ),
                headers=auth_headers,
            )
            self.assertEqual(st_lk_a, 200)
            self.assertEqual(res_lk_a["state"], "not_found_at_settled_read")

            # --- Case B: pre-commit pause -> caller 504 -> manager stop -> release & commit ---
            clear_pause_files()
            (pause_dir / "arm.json").write_text(
                json.dumps({"kind": "expense_create"}), encoding="utf-8"
            )
            st_to_b, res_to_b = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=make_create_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-stop-commit-1",
                    travel_id=travel_id,
                    branch_id=branch_id,
                    entity_id="exp-stop-commit-1",
                    expected_revision_id=base_head,
                    title="停服提交测试消费",
                    amount_cents=5566,
                ),
                headers=auth_headers,
                timeout=5.0,
            )
            self.assertEqual(st_to_b, 504)
            self.assertEqual(res_to_b, {"ok": False, "error": "exchange_timeout"})
            self.assertTrue((pause_dir / "entered.json").is_file())
            old_pid_b = int(
                json.loads((pause_dir / "entered.json").read_text(encoding="utf-8"))["pid"]
            )

            console_request(record, "/api/sync-stop", {})
            ctrl_deadline = time.monotonic() + 5.0
            while (pairing_dir / "control.json").exists() and time.monotonic() < ctrl_deadline:
                time.sleep(0.02)
            self.assertFalse((pairing_dir / "control.json").exists())

            # While still paused in drain window, restart MUST fail to acquire server.lock.
            with self.assertRaises(RuntimeError) as lock_ctx_b:
                LanSyncManager(self.folder).start()
            self.assertIn("已有正在运行的同步服务", str(lock_ctx_b.exception))

            # Release pause BEFORE drain timeout -> task commits cleanly before loop/lock close.
            (pause_dir / "release.flag").write_text("go\n", encoding="utf-8")
            snap_stopped_b = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_stopped_b["error"])
            self.assertFalse(snap_stopped_b["sync"]["running"])
            self.assertTrue((pause_dir / "released.json").is_file())

            # Restart via real manager entry (/api/sync-start).
            console_request(record, "/api/sync-start", {})
            snap_restarted_b = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_restarted_b["error"])
            self.assertTrue(snap_restarted_b["sync"]["running"])
            self.assertEqual(snap_restarted_b["sync"]["lan_port"], port)
            self.assertEqual(snap_restarted_b["sync"]["cert_sha256"], pin)

            events_b = parse_log_events()
            shutdowns_b = [
                e
                for e in events_b
                if e.get("event") == "pairing_server_shutdown" and e.get("pid") == old_pid_b
            ]
            self.assertEqual(len(shutdowns_b), 1)
            sd_b = shutdowns_b[0]
            self.assertEqual(
                sd_b["stage_order"],
                ["listeners_stopped", "tasks_drained", "loop_closed", "lock_released"],
            )
            st_b = sd_b["stages"]
            self.assertLessEqual(st_b["listeners_stopped"], st_b["tasks_drained"])
            self.assertLessEqual(st_b["tasks_drained"], st_b["loop_closed"])
            self.assertLessEqual(st_b["loop_closed"], st_b["lock_released"])
            self.assertEqual(sd_b["exchange"]["cancelled_rolled_back"], [])
            self.assertTrue(
                any(
                    o.get("kind") == "expense_create"
                    and o.get("outcome") == "completed"
                    and o.get("ok") is True
                    for o in sd_b["exchange"]["outcomes"]
                )
            )
            self.assertEqual(sd_b["exchange"]["inflight_remaining"], 0)
            self.assertFalse(sd_b["exchange"]["in_transaction"])

            acquired_after_b = [
                e
                for e in events_b
                if e.get("event") == "pairing_server_lock_acquired"
                and e.get("pid") not in (old_pid_a, old_pid_b)
            ]
            self.assertTrue(acquired_after_b)
            self.assertGreaterEqual(acquired_after_b[-1]["ts"], st_b["lock_released"])

            # Verify ledger, receipt-lookup, and outbound queue after Case B commit + restart.
            head_b, expenses_b, outbound_b = read_branch_state(branch_id)
            self.assertNotEqual(head_b, base_head)
            self.assertEqual(len(expenses_b), 3)
            by_id_b = {e["id"]: e for e in expenses_b}
            self.assertIn("exp-stop-commit-1", by_id_b)
            self.assertEqual(by_id_b["exp-stop-commit-1"]["amount_cents"], 5566)
            self.assertEqual(outbound_b, base_outbound)

            st_lk_b, res_lk_b = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=make_lookup_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-stop-commit-1",
                ),
                headers=auth_headers,
            )
            self.assertEqual(st_lk_b, 200)
            self.assertEqual(res_lk_b["state"], "committed")
            self.assertEqual(res_lk_b["receipt"]["result_revision_id"], head_b)

            # Outbound patch queue is still cleanly pullable after restart.
            st_pull, res_pull = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                raw_body=b"{}",
                headers=auth_headers,
            )
            self.assertEqual(st_pull, 200)
            self.assertEqual(len(res_pull["items"]), 1)
            self.assertEqual(res_pull["items"][0]["entity_id"], "exp-seed-metro-1")

            # --- Case C: expense COMMITTED, checkpoint NOT yet updated -> stop -> cancel ---
            # Shutdown report must distinguish task cancellation from tx rollback; after restart,
            # receipt-lookup returns the committed receipt and replay enters the ledger ONCE.
            clear_pause_files()
            (pause_dir / "arm.json").write_text(
                json.dumps({"kind": "expense_create_after_commit"}), encoding="utf-8"
            )
            postcommit_raw = make_create_bytes(
                dataset_id=dataset_id,
                source_device_id=biz_id,
                operation_id="op-stop-postcommit-1",
                travel_id=travel_id,
                branch_id=branch_id,
                entity_id="exp-stop-postcommit-1",
                expected_revision_id=head_b,
                title="已提交未更新检查点测试消费",
                amount_cents=6677,
            )
            st_to_c, res_to_c = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=postcommit_raw,
                headers=auth_headers,
                timeout=5.0,
            )
            self.assertEqual(st_to_c, 504)
            self.assertEqual(res_to_c, {"ok": False, "error": "exchange_timeout"})
            self.assertTrue((pause_dir / "entered.json").is_file())
            old_pid_c = int(
                json.loads((pause_dir / "entered.json").read_text(encoding="utf-8"))["pid"]
            )

            console_request(record, "/api/sync-stop", {})
            ctrl_deadline = time.monotonic() + 5.0
            while (pairing_dir / "control.json").exists() and time.monotonic() < ctrl_deadline:
                time.sleep(0.02)
            self.assertFalse((pairing_dir / "control.json").exists())

            # While old server is still draining after commit, new instance MUST NOT take over.
            with self.assertRaises(RuntimeError) as lock_ctx_c:
                LanSyncManager(self.folder).start()
            self.assertIn("已有正在运行的同步服务", str(lock_ctx_c.exception))

            # Drain timeout cancels the post-commit task (BEFORE checkpoint update).
            snap_stopped_c = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_stopped_c["error"])
            self.assertFalse(snap_stopped_c["sync"]["running"])
            self.assertTrue((pause_dir / "cancelled.json").is_file())

            # Verify checkpoint_id is STILL NULL on the newly committed version before restart!
            head_c, expenses_c, _ = read_branch_state(branch_id)
            self.assertNotEqual(head_c, head_b)
            self.assertEqual(
                sum(1 for e in expenses_c if e["id"] == "exp-stop-postcommit-1"),
                1,
            )
            with closing(sqlite3.connect(trip_db)) as db:
                ckpt_before = db.execute(
                    "SELECT checkpoint_id FROM versions WHERE id = ?", (head_c,)
                ).fetchone()
            self.assertIsNotNone(ckpt_before)
            self.assertIsNone(ckpt_before[0])

            # Restart via real manager entry (/api/sync-start) on the same persisted port.
            console_request(record, "/api/sync-start", {})
            snap_restarted_c = self._wait_idle(record, timeout=20.0)
            self.assertIsNone(snap_restarted_c["error"])
            self.assertTrue(snap_restarted_c["sync"]["running"])
            self.assertEqual(snap_restarted_c["sync"]["lan_port"], port)
            self.assertEqual(snap_restarted_c["sync"]["cert_sha256"], pin)

            events_c = parse_log_events()
            shutdowns_c = [
                e
                for e in events_c
                if e.get("event") == "pairing_server_shutdown" and e.get("pid") == old_pid_c
            ]
            self.assertEqual(len(shutdowns_c), 1)
            sd_c = shutdowns_c[0]
            self.assertTrue(sd_c["ok"])
            self.assertTrue(sd_c["completed"])
            self.assertFalse(sd_c["lock_held"])
            self.assertTrue(sd_c["loop_closed"])
            self.assertEqual(
                sd_c["stage_order"],
                ["listeners_stopped", "tasks_drained", "loop_closed", "lock_released"],
            )
            ex_c = sd_c["exchange"]
            # Report MUST distinguish task cancellation from SQLite transaction rollback!
            self.assertEqual(ex_c["cancelled_tasks"], ["expense_create"])
            self.assertEqual(ex_c["cancelled_after_commit"], ["expense_create"])
            self.assertEqual(ex_c["cancelled_rolled_back"], [])
            self.assertEqual(ex_c["rolled_back_transactions"], [])
            self.assertTrue(
                any(
                    o.get("kind") == "expense_create"
                    and o.get("task_status") == "cancelled"
                    and o.get("tx_status") == "committed"
                    and o.get("outcome") == "cancelled_after_commit"
                    and o.get("checkpoint_updated") is False
                    and o.get("version_id") == head_c
                    for o in ex_c["outcomes"]
                )
            )
            acquired_after_c = [
                e
                for e in events_c
                if e.get("event") == "pairing_server_lock_acquired"
                and e.get("pid") not in (old_pid_a, old_pid_b, old_pid_c)
            ]
            self.assertTrue(acquired_after_c)
            self.assertGreaterEqual(acquired_after_c[-1]["ts"], sd_c["stages"]["lock_released"])

            # After restart: receipt-lookup recovers original receipt, replay succeeds idempotently
            # and updates checkpoint, and ledger contains the expense EXACTLY ONCE!
            st_lk_c, res_lk_c = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=make_lookup_bytes(
                    dataset_id=dataset_id,
                    source_device_id=biz_id,
                    operation_id="op-stop-postcommit-1",
                ),
                headers=auth_headers,
            )
            self.assertEqual(st_lk_c, 200)
            self.assertEqual(res_lk_c["state"], "committed")
            self.assertEqual(res_lk_c["receipt"]["result_revision_id"], head_c)

            st_rep_c, res_rep_c = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=postcommit_raw,
                headers=auth_headers,
            )
            self.assertEqual(st_rep_c, 200)
            self.assertTrue(res_rep_c["replayed"])
            self.assertEqual(res_rep_c["state"], "committed")
            self.assertEqual(res_rep_c["receipt"]["result_revision_id"], head_c)
            head_c2, expenses_c2, _ = read_branch_state(branch_id)
            self.assertEqual(head_c2, head_c)
            self.assertEqual(len(expenses_c2), 4)
            self.assertEqual(
                sum(1 for e in expenses_c2 if e["id"] == "exp-stop-postcommit-1"),
                1,
            )
            with closing(sqlite3.connect(trip_db)) as db:
                ckpt_after = db.execute(
                    "SELECT checkpoint_id FROM versions WHERE id = ?", (head_c,)
                ).fetchone()
            self.assertIsNotNone(ckpt_after)
            self.assertIsNotNone(ckpt_after[0])

    @unittest.skipUnless(
        sync_backend_python() is not None,
        "backend .venv python not available for LAN sync subprocess",
    )
    def test_windows_manager_stop_timeout_preserves_process_and_allows_retry(
        self,
    ):
        """Windows stop timeout must NOT hard-kill the cleaning process and must allow retry.

        Verifies against a real lan_pairing subprocess with a pre-commit paused business tx:
        1. With Windows hard-kill semantics enabled (_terminate_is_hard_kill=True) and a short
           stop timeout, manager.stop() times out and raises a clear "停服尚未完成 / 已保留原进程 /
           请稍后重试" error WITHOUT ever calling proc.terminate() or proc.kill().
        2. manager._proc is preserved and the old process stays alive holding server.lock.
        3. While the old instance is still cleaning up, neither manager.start() nor a fresh
           LanSyncManager(folder).start() can take over server.lock.
        4. Retrying manager.stop() later succeeds once cleanup completes and releases server.lock,
           and subsequent manager.start() restarts cleanly on the persisted port.
        """
        from desktop.lan_sync import _is_state_dir_locked

        pause_dir = prepare(self.folder / "win-pause-gate")
        test_env = {
            "TRAVELFLOW_TEST_EXCHANGE_PAUSE_DIR": str(pause_dir),
            "TRAVELFLOW_LAN_EXCHANGE_OP_TIMEOUT": "0.35",
            "TRAVELFLOW_LAN_SHUTDOWN_DRAIN_TIMEOUT": "1.6",
        }
        with (
            patch.dict(os.environ, test_env),
            patch("desktop.lan_sync._terminate_is_hard_kill", return_value=True),
        ):
            manager = LanSyncManager(self.folder, stop_timeout=0.35)
            started = manager.start(bind_host="127.0.0.1", port=0)
            host = started["lan_host"]
            port = started["lan_port"]
            snap = manager.snapshot()
            pin = snap["cert_sha256"]
            trip = snap["trip"]
            pairing = snap["pairing"]
            assert pairing is not None and trip is not None

            # Pair & authorize a device via the manager's public API.
            paired_id = "paired-win-stop-1"
            biz_id = "biz-win-stop-1"
            nonce = secrets.token_hex(12)
            st_req, req = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": pairing["pairing_session_id"],
                    "pairing_code": pairing["pairing_code"],
                    "device_id": paired_id,
                    "device_name": "Win Timeout Phone",
                    "client_nonce": nonce,
                },
            )
            self.assertEqual(st_req, 200)
            sas = compute_sas_code(
                pairing_code=pairing["pairing_code"],
                cert_sha256=pin,
                pairing_session_id=pairing["pairing_session_id"],
                device_id=paired_id,
                client_nonce=nonce,
                server_nonce=req["server_nonce"],
            )
            manager.approve(request_id=req["request_id"], sas_code=sas)
            st_done, done = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/complete",
                expected_cert_sha256=pin,
                body={
                    "request_id": req["request_id"],
                    "device_id": paired_id,
                    "client_nonce": nonce,
                    "sas_code": sas,
                },
            )
            self.assertEqual(st_done, 200)
            auth_headers = {
                "Authorization": f"Bearer {done['device_token']}",
                "X-Device-Id": paired_id,
            }
            manager.authorize_trip(device_id=paired_id, source_device_id=biz_id)

            # Arm pre-commit pause and trigger caller 504 timeout.
            (pause_dir / "arm.json").write_text(
                json.dumps({"kind": "expense_create"}), encoding="utf-8"
            )
            raw_cmd = json.dumps(
                {
                    "profile": "p1-host-control-1",
                    "kind": "expense.create",
                    "operation": {
                        "dataset_id": trip["dataset_id"],
                        "source_device_id": biz_id,
                        "operation_id": "op-win-stop-timeout-1",
                    },
                    "target": {
                        "travel_id": trip["travel_id"],
                        "branch_id": trip["branch_id"],
                        "entity_id": "exp-win-stop-timeout-1",
                    },
                    "expected_revision_id": trip["head_revision_id"],
                    "payload": {
                        "title": "Windows 停服超时保留清理测试",
                        "amount_cents": 2468,
                        "currency": "CNY",
                        "paid_on": None,
                        "category": "transport",
                        "day": None,
                        "activity_id": None,
                        "notes": "win-stop-timeout",
                        "receipt_ids": [],
                        "allow_shared_receipts": False,
                        "budget_item_id": None,
                        "settles_budget": False,
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8")
            st_to, res_to = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=raw_cmd,
                headers=auth_headers,
                timeout=5.0,
            )
            self.assertEqual(st_to, 504)
            self.assertEqual(res_to, {"ok": False, "error": "exchange_timeout"})
            self.assertTrue((pause_dir / "entered.json").is_file())

            proc = manager._proc
            assert proc is not None
            with (
                patch.object(proc, "terminate", wraps=proc.terminate) as spy_terminate,
                patch.object(proc, "kill", wraps=proc.kill) as spy_kill,
            ):
                # 1. First stop() times out while the old process is still draining (1.6s > 0.35s).
                with self.assertRaises(RuntimeError) as stop_exc:
                    manager.stop(timeout=0.35)
                msg = str(stop_exc.exception)
                self.assertIn("停服尚未完成", msg)
                self.assertIn("已保留原进程", msg)
                self.assertIn("请稍后重试", msg)

                # 2. Windows hard-kill MUST NOT be called; old process stays alive & attached.
                spy_terminate.assert_not_called()
                spy_kill.assert_not_called()
                self.assertIs(manager._proc, proc)
                self.assertIsNone(proc.poll())
                self.assertTrue(_is_state_dir_locked(manager.pairing_dir))

                # 3. While old process is still cleaning up, NO new instance may take over!
                with self.assertRaises(RuntimeError) as takeover_same:
                    manager.start()
                self.assertIn("已有正在运行的同步服务", str(takeover_same.exception))
                with self.assertRaises(RuntimeError) as takeover_other:
                    LanSyncManager(self.folder).start()
                self.assertIn("已有正在运行的同步服务", str(takeover_other.exception))
                self.assertIs(manager._proc, proc)

                # 4. Retry stop() with sufficient timeout -> succeeds cleanly once cleanup finishes!
                manager.stop(timeout=10.0)
                spy_terminate.assert_not_called()
                spy_kill.assert_not_called()

            self.assertIsNone(manager._proc)
            self.assertEqual(proc.poll(), 0)
            self.assertFalse(_is_state_dir_locked(manager.pairing_dir))
            self.assertTrue((pause_dir / "cancelled.json").is_file())

            # 5. Restart now acquires server.lock cleanly on the persisted port!
            try:
                restarted = manager.start()
                self.assertEqual(restarted["lan_port"], port)
                self.assertTrue(_is_state_dir_locked(manager.pairing_dir))
            finally:
                manager.stop(timeout=10.0)

    @unittest.skipUnless(
        sync_backend_python() is not None,
        "backend .venv python not available for LAN sync subprocess",
    )
    def test_console_open_isolated_sync_trip_edit_via_travel_api_conflict_and_reopen(self):
        """End-to-end: open isolated sync DB in application-qa, edit mobile expense, verify queue.

        Covers:
        1. Sync service initializes <folder>/lan-sync/trip/travel.sqlite; selects non-default
           trip & non-primary branch (杭州两日游 / 西溪备选); mobile adds 17.23 CNY via HTTPS.
        2. Conflict guard: when another DB (qa/qa.sqlite) is running, Console.launch rejects
           switching to travel.sqlite with a clear message naming qa.sqlite and preserves it.
        3. Real application-qa backend (desktop/backend.py -> browser_server.py) opens the EXACT
           same lan-sync/trip/travel.sqlite concurrently with lan_pairing; normal travel page APIs
           show the mobile expense and amount-only PUT (17.23 -> 21.50) atomically updates the
           ledger and enqueues an unsent expense.patch pulled & confirmed by the paired client.
        4. Closing & reopening the console preserves preferences (application-qa + travel.sqlite),
           selected trip/branch, updated ledger, and confirmed outbound queue.
        """
        from desktop.runtime import validate as runtime_validate

        backend_py = sync_backend_python()
        assert backend_py is not None
        repo_root = Path(__file__).resolve().parents[2]
        handoff_script = repo_root / "backend" / "scripts" / "exchange_trip_handoff.py"

        record = open_console(self.folder, browser=False)
        console_request(record, "/api/sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap = self._wait_idle(record)
        self.assertIsNone(snap["error"])
        sync = snap["sync"]
        host = sync["lan_host"]
        port = sync["lan_port"]
        pin = sync["cert_sha256"]
        trip_db = (self.folder / "lan-sync" / "trip" / "travel.sqlite").resolve()
        self.assertEqual(sync["trip_db"], str(trip_db))
        self.assertTrue(sync["trip_db_exists"])
        self.assertEqual(sync["trip"]["database"], str(trip_db))

        # Seed 2nd fictional trip and switch selected target to 杭州两日游 / 西溪备选.
        seeded = subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "add-second-fictional-trip",
                "--database",
                str(trip_db),
            ],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        hz = json.loads(seeded.stdout)["second_trip"]
        hz_tid = hz["travel_id"]
        hz_fork_bid = hz["fork_branch_id"]
        hz_fork_head = hz["fork_revision_id"]
        dataset_id = sync["trip"]["dataset_id"]

        console_request(
            record,
            "/api/sync-select-target",
            {"travel_id": hz_tid, "branch_id": hz_fork_bid},
        )
        snap_sel = self._wait_idle(record)
        self.assertIsNone(snap_sel["error"])
        self.assertEqual(snap_sel["sync"]["trip"]["travel_id"], hz_tid)
        self.assertEqual(snap_sel["sync"]["trip"]["branch_id"], hz_fork_bid)

        # Pair & authorize a device on 杭州两日游 / 西溪备选, then submit 17.23 CNY expense.
        console_request(record, "/api/sync-open-pairing", {"ttl_seconds": 120})
        snap_pair = self._wait_idle(record)
        self.assertIsNone(snap_pair["error"])
        pairing = snap_pair["sync"]["pairing"]
        paired_id = "paired-qa-open-1"
        biz_id = "biz-qa-open-1"
        nonce = secrets.token_hex(12)
        st_req, req = pinned_https_request(
            host,
            port,
            "POST",
            "/pair/request",
            expected_cert_sha256=pin,
            body={
                "pairing_session_id": pairing["pairing_session_id"],
                "pairing_code": pairing["pairing_code"],
                "device_id": paired_id,
                "device_name": "QA Open Phone",
                "client_nonce": nonce,
            },
        )
        self.assertEqual(st_req, 200)
        sas = compute_sas_code(
            pairing_code=pairing["pairing_code"],
            cert_sha256=pin,
            pairing_session_id=pairing["pairing_session_id"],
            device_id=paired_id,
            client_nonce=nonce,
            server_nonce=req["server_nonce"],
        )
        console_request(
            record, "/api/sync-approve", {"request_id": req["request_id"], "sas_code": sas}
        )
        self.assertIsNone(self._wait_idle(record)["error"])
        st_done, done = pinned_https_request(
            host,
            port,
            "POST",
            "/pair/complete",
            expected_cert_sha256=pin,
            body={
                "request_id": req["request_id"],
                "device_id": paired_id,
                "client_nonce": nonce,
                "sas_code": sas,
            },
        )
        self.assertEqual(st_done, 200)
        base_hdr = {
            "Authorization": f"Bearer {done['device_token']}",
            "X-Device-Id": paired_id,
        }
        console_request(
            record,
            "/api/sync-authorize",
            {
                "device_id": paired_id,
                "source_device_id": biz_id,
                "travel_id": hz_tid,
                "branch_id": hz_fork_bid,
                "can_read_expense_snapshot": True,
                "can_read_itinerary_snapshot": True,
            },
        )
        self.assertIsNone(self._wait_idle(record)["error"])

        st_sc, bd_sc = pinned_https_request(
            host,
            port,
            "GET",
            "/exchange/scope",
            expected_cert_sha256=pin,
            headers={**base_hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
        )
        self.assertEqual(st_sc, 200)
        gv = bd_sc["scope"]["grant_version"]
        auth_hdr = {**base_hdr, "X-Exchange-Grant-Version": gv}

        create_raw = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": dataset_id,
                    "source_device_id": biz_id,
                    "operation_id": "op-qa-open-1",
                },
                "target": {
                    "travel_id": hz_tid,
                    "branch_id": hz_fork_bid,
                    "entity_id": "exp-qa-open-1",
                },
                "expected_revision_id": hz_fork_head,
                "payload": {
                    "title": "西溪摇橹船票",
                    "amount_cents": 1723,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "ticket",
                    "day": None,
                    "activity_id": None,
                    "notes": "手机离线记账",
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        st_cr, bd_cr = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=create_raw,
            headers=auth_hdr,
        )
        self.assertEqual(st_cr, 200)
        mobile_head = bd_cr["receipt"]["result_revision_id"]

        # 2. Verify conflict protection when another database (qa/qa.sqlite) is running,
        #    and verify runtime.validate accepts lan-sync/trip/travel.sqlite under qa/.
        qa_dir = prepare(self.folder / "qa")
        other_db = (qa_dir / "qa.sqlite").resolve()
        ready_doc = {
            "ready": True,
            "errors": [],
            "mode": "wsl",
            "backend_python": str(backend_py),
            "node": "node",
            "dist": ".next-desktop-wsl",
            "build_id": "fixture-build",
        }
        other_running = {
            "ready": True,
            "selection": {
                "profile": "application-qa",
                "mode": "wsl",
                "project": str(repo_root),
                "backend_cwd": str(repo_root / "backend"),
                "database": str(other_db),
                "env_file": str((qa_dir / "qa.env").resolve()),
            },
            "services": [
                {"role": "backend", "port": 18411, "database": str(other_db), "healthy": True},
                {"role": "frontend", "port": 18412, "healthy": True},
            ],
        }
        with (
            patch("desktop.console.doctor", return_value=ready_doc),
            patch("desktop.application.doctor", return_value=ready_doc),
            patch("desktop.console.current", return_value=other_running),
            patch("desktop.console.ensure_host_ports"),
        ):
            local_console = Console(self.folder)
            local_console.active = qa_dir
            local_console.inspect(
                {
                    "profile": "application-qa",
                    "database": str(trip_db),
                    "ports": [18411, 18412],
                }
            )
            self.assertEqual(local_console.preview["selection"]["database"], str(trip_db))
            runtime_validate(qa_dir, local_console.preview["selection"], [18411, 18412])
            with self.assertRaises(ValueError) as conflict_err:
                local_console.launch({"confirmation": local_console.preview["confirmation"]})
            self.assertIn("qa.sqlite", str(conflict_err.exception))
            self.assertIn("已保留原实例", str(conflict_err.exception))
            self.assertIn("请先停止当前应用", str(conflict_err.exception))
            self.assertEqual(local_console.active, qa_dir)
            self.assertFalse((self.folder / "preferences.json").exists())

        # 3. Launch REAL application-qa backend (desktop/backend.py -> browser_server.py) on the
        #    EXACT same lan-sync/trip/travel.sqlite while lan_pairing is running concurrently!
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            qa_backend_port = sock.getsockname()[1]
        qa_env_file = qa_dir / "qa.env"
        if not qa_env_file.exists():
            qa_env_file.write_text("# Isolated QA\n", encoding="utf-8")
        svc_token = secrets.token_hex(16)
        svc_instance = secrets.token_hex(8)
        qa_env = {
            **os.environ,
            "APP_ENV_FILE": str(qa_env_file),
            "APP_HOST": "127.0.0.1",
            "APP_PORT": str(qa_backend_port),
            "SESSION_DB_PATH": str(trip_db),
            "TRAVELFLOW_PROBE_INSTANCE": svc_instance,
            "TRAVELFLOW_SERVICE_TOKEN": svc_token,
            "TRAVELFLOW_RUNTIME_PROFILE": "application-qa",
            "LLM_API_KEY": "",
            "SEARCH_API_KEY": "",
            "AMAP_API_KEY": "",
            "PYTHONIOENCODING": "utf-8",
        }
        backend_proc = subprocess.Popen(
            [
                str(backend_py),
                str(repo_root / "desktop" / "backend.py"),
                "serve",
                "--port",
                str(qa_backend_port),
            ],
            cwd=repo_root / "backend",
            env=qa_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def qa_api(method: str, path: str, body=None, headers=None):
            req_headers = {"Content-Type": "application/json", **(headers or {})}
            data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_obj = urllib.request.Request(
                f"http://127.0.0.1:{qa_backend_port}{path}",
                data=data,
                headers=req_headers,
                method=method,
            )
            with opener.open(req_obj, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            ready_deadline = time.monotonic() + 20.0
            rt_info = None
            while time.monotonic() < ready_deadline:
                if backend_proc.poll() is not None:
                    err_txt = (backend_proc.stderr.read() or b"").decode("utf-8", errors="replace")
                    self.fail(f"application-qa backend exited early: {err_txt[-2000:]}")
                try:
                    rt_info = qa_api(
                        "GET",
                        "/_travelflow_runtime",
                        headers={"X-TravelFlow-Control": svc_token},
                    )
                    break
                except (OSError, urllib.error.URLError):
                    time.sleep(0.1)
            self.assertIsNotNone(rt_info)
            assert rt_info is not None
            self.assertEqual(rt_info["database"], str(trip_db))
            self.assertEqual(rt_info["config_source"], "fixed-qa")
            self.assertTrue(rt_info["database_opened"])

            # Normal travel page APIs read the selected trip & non-primary branch + mobile expense.
            sess_detail = qa_api("GET", f"/api/sessions/{hz_tid}")
            self.assertEqual(sess_detail["session"]["title"], "杭州两日游")
            self.assertIn(hz_fork_bid, {b["id"] for b in sess_detail["branches"]})
            branch_versions = sess_detail["versions"][hz_fork_bid]
            self.assertEqual(branch_versions[-1]["id"], mobile_head)

            msgs = qa_api("GET", f"/api/branches/{hz_fork_bid}/messages")
            self.assertIn("messages", msgs)

            ver_before = qa_api("GET", f"/api/versions/{mobile_head}")
            exps_before = ver_before["itinerary"]["expenses"]
            mobile_exp = next((e for e in exps_before if e["id"] == "exp-qa-open-1"), None)
            self.assertIsNotNone(mobile_exp)
            assert mobile_exp is not None
            self.assertEqual(mobile_exp["amount_cents"], 1723)
            self.assertEqual(mobile_exp["title"], "西溪摇橹船票")

            # Edit amount (17.23 -> 21.50) with the exact TravelLedger ExpenseInput payload.
            edit_payload = {
                "title": mobile_exp["title"],
                "amount": "21.50",
                "category": mobile_exp["category"],
                "day": mobile_exp["day"],
                "activity_id": mobile_exp["activity_id"],
                "notes": mobile_exp["notes"],
                "receipt_ids": mobile_exp.get("receipt_ids") or [],
                "budget_item_id": mobile_exp["budget_item_id"],
                "settles_budget": mobile_exp["settles_budget"],
            }
            ver_after = qa_api(
                "PUT", f"/api/versions/{mobile_head}/expenses/exp-qa-open-1", edit_payload
            )
            edited_head = ver_after["version"]["id"]
            self.assertNotEqual(edited_head, mobile_head)
            exps_after = ver_after["itinerary"]["expenses"]
            self.assertEqual(len(exps_after), 2)
            self.assertEqual(
                next(e["amount_cents"] for e in exps_after if e["id"] == "exp-qa-open-1"),
                2150,
            )

            # Management page immediately sees updated ledger & 1 pending outbound patch!
            snap_after_edit = console_request(record, "/api/state")
            self.assertEqual(snap_after_edit["sync"]["trip"]["head_revision_id"], edited_head)
            self.assertEqual(snap_after_edit["sync"]["trip"]["paid_cents"], 4200 + 2150)
            self.assertEqual(snap_after_edit["sync"]["trip"]["pending_outbound_count"], 1)
            self.assertEqual(snap_after_edit["sync"]["trip"]["confirmed_outbound_count"], 0)

            # Paired mobile client pulls the patch enqueued by the travel page & confirms it.
            st_pull, bd_pull = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                raw_body=b"{}",
                headers=auth_hdr,
            )
            self.assertEqual(st_pull, 200)
            self.assertEqual(len(bd_pull["items"]), 1)
            patch_item = bd_pull["items"][0]
            self.assertEqual(patch_item["entity_id"], "exp-qa-open-1")
            self.assertEqual(patch_item["expected_revision_id"], mobile_head)
            self.assertEqual(patch_item["source_revision_id"], edited_head)
            patch_cmd = json.loads(patch_item["raw_command_json"])
            self.assertEqual(patch_cmd["patch"]["amount_cents"], 2150)

            confirm_receipt = {
                "ok": True,
                "replayed": False,
                "state": "committed",
                "receipt": {
                    "operation": {
                        "dataset_id": patch_item["dataset_id"],
                        "source_device_id": patch_item["source_device_id"],
                        "operation_id": patch_item["operation_id"],
                    },
                    "kind": "expense.patch",
                    "canonical_profile": "p1-host-intent-c14n-1",
                    "intent_sha256": patch_item["intent_sha256"],
                    "effect": "changed",
                    "result_revision_id": "m-rev-qa-open-2",
                    "synced_desktop_revision_id": edited_head,
                    "travel_id": hz_tid,
                    "branch_id": hz_fork_bid,
                    "entity_id": "exp-qa-open-1",
                    "origin_direction": "received",
                },
            }
            st_conf, bd_conf = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=pin,
                raw_body=json.dumps(confirm_receipt, ensure_ascii=False).encode("utf-8"),
                headers=auth_hdr,
            )
            self.assertEqual(st_conf, 200)
            self.assertTrue(bd_conf["confirmed"])

            # Other branches remain untouched!
            snap_confirmed = console_request(record, "/api/state")
            self.assertEqual(snap_confirmed["sync"]["trip"]["pending_outbound_count"], 0)
            self.assertEqual(snap_confirmed["sync"]["trip"]["confirmed_outbound_count"], 1)
            avail_by_id = {
                (t["travel_id"], b["branch_id"]): b["paid_cents"]
                for t in snap_confirmed["sync"]["available_trips"]
                for b in t["branches"]
            }
            self.assertEqual(avail_by_id[(hz_tid, hz["main_branch_id"])], 15000)
            self.assertEqual(avail_by_id[(hz_tid, hz_fork_bid)], 4200 + 2150)
        finally:
            try:
                qa_api("POST", "/_travelflow_shutdown", headers={"X-TravelFlow-Control": svc_token})
            except Exception:
                backend_proc.terminate()
            try:
                backend_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                backend_proc.kill()
                backend_proc.wait(timeout=5)
            for stream in (backend_proc.stdout, backend_proc.stderr):
                if stream is not None:
                    stream.close()

        # 4. Persist isolated sync DB selection through Console.inspect/launch, close & reopen
        #    the real console, and confirm the reopened data source & ledger state!
        with (
            patch("desktop.console.doctor", return_value=ready_doc),
            patch("desktop.application.doctor", return_value=ready_doc),
            patch("desktop.console.current", return_value=None),
            patch("desktop.console.ensure_host_ports"),
            patch("desktop.console.start"),
        ):
            local_console = Console(self.folder)
            local_console.inspect(
                {
                    "profile": "application-qa",
                    "database": str(trip_db),
                    "ports": [18411, 18412],
                }
            )
            local_console.launch({"confirmation": local_console.preview["confirmation"]})

        close_console(self.folder)
        record2 = open_console(self.folder, browser=False)
        snap_reopened = console_request(record2, "/api/state")
        self.assertEqual(snap_reopened["preferences"]["profile"], "application-qa")
        self.assertEqual(snap_reopened["preferences"]["database"], str(trip_db))
        self.assertEqual(snap_reopened["sync"]["trip_db"], str(trip_db))
        self.assertEqual(snap_reopened["sync"]["trip"]["travel_id"], hz_tid)
        self.assertEqual(snap_reopened["sync"]["trip"]["branch_id"], hz_fork_bid)
        self.assertEqual(snap_reopened["sync"]["trip"]["paid_cents"], 4200 + 2150)
        self.assertEqual(snap_reopened["sync"]["trip"]["pending_outbound_count"], 0)
        self.assertEqual(snap_reopened["sync"]["trip"]["confirmed_outbound_count"], 1)

    def test_console_distinguishes_offline_deliverable_vs_revoked_outbox_across_restart(self):
        backend_py = sync_backend_python()
        if backend_py is None:
            self.skipTest("backend Python 3.13+ venv not available")

        def wait_sync_idle(rec: dict, timeout: float = 30.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snap = console_request(rec, "/api/state")
                if not snap.get("busy"):
                    return snap
                time.sleep(0.1)
            self.fail("console stayed busy")

        def pair_via_console(rec: dict, *, dev_id: str, dev_name: str) -> tuple[str, str, int, str]:
            console_request(rec, "/api/sync-open-pairing", {"ttl_seconds": 120})
            snap_p = wait_sync_idle(rec)
            bundle = snap_p["sync"]["pairing"]
            self.assertIsNotNone(bundle)
            host, port = bundle["lan_host"], int(bundle["lan_port"])
            pin = bundle["cert_sha256"]
            nonce = f"nonce-{dev_id}"
            st_r, req = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": bundle["pairing_session_id"],
                    "pairing_code": bundle["pairing_code"],
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "client_nonce": nonce,
                },
            )
            self.assertEqual(st_r, 200)
            sas = compute_sas_code(
                pairing_code=bundle["pairing_code"],
                cert_sha256=pin,
                pairing_session_id=bundle["pairing_session_id"],
                device_id=dev_id,
                client_nonce=nonce,
                server_nonce=req["server_nonce"],
            )
            console_request(
                rec,
                "/api/sync-approve",
                {"request_id": req["request_id"], "sas_code": sas},
            )
            wait_sync_idle(rec)
            st_c, comp = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/complete",
                expected_cert_sha256=pin,
                body={
                    "request_id": req["request_id"],
                    "device_id": dev_id,
                    "client_nonce": nonce,
                    "sas_code": sas,
                },
            )
            self.assertEqual(st_c, 200)
            return str(comp["device_token"]), host, port, pin

        def desktop_edit_amount(
            db_path: Path, *, version_id: str, expense_id: str, title: str, amount: str
        ) -> str:
            script = (
                "import asyncio, sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path('backend').resolve()))\n"
                "sys.path.insert(0, str(Path('backend/tests').resolve()))\n"
                "from test_exchange_receive_trip import _open_isolated_app, _close_isolated_app\n"
                "async def main():\n"
                "    conn, _s, cp_cm, _g, client = await _open_isolated_app(Path(sys.argv[1]))\n"
                "    try:\n"
                "        r = await client.put(\n"
                "            f'/api/versions/{sys.argv[2]}/expenses/{sys.argv[3]}',\n"
                "            json={'title': sys.argv[4], 'amount': sys.argv[5], "
                "'category': 'meal', 'notes': 'console-test'},\n"
                "        )\n"
                "        assert r.status_code == 200, r.text\n"
                "        print(r.json()['version']['id'])\n"
                "    finally:\n"
                "        await _close_isolated_app(conn, cp_cm, client)\n"
                "asyncio.run(main())\n"
            )
            proc = subprocess.run(
                [
                    str(backend_py),
                    "-c",
                    script,
                    str(db_path),
                    version_id,
                    expense_id,
                    title,
                    amount,
                ],
                cwd=Path(__file__).resolve().parents[2],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=True,
            )
            return proc.stdout.strip().splitlines()[-1]

        record = open_console(self.folder, browser=False)
        console_request(record, "/api/sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap_started = wait_sync_idle(record)
        self.assertTrue(snap_started["sync"]["running"])
        trip = snap_started["sync"]["trip"]
        trip_db = Path(trip["database"])
        dataset_id, travel_id, branch_id = trip["dataset_id"], trip["travel_id"], trip["branch_id"]
        head_rev = trip["head_revision_id"]

        # Pair & authorize Phone A (to be revoked) and Phone B (stays active offline).
        tok_a, host, port, pin = pair_via_console(
            record, dev_id="console-dev-a", dev_name="控制台手机 A"
        )
        tok_b, _, _, _ = pair_via_console(record, dev_id="console-dev-b", dev_name="控制台手机 B")
        hdr_a = {"Authorization": f"Bearer {tok_a}", "X-Device-Id": "console-dev-a"}
        hdr_b = {"Authorization": f"Bearer {tok_b}", "X-Device-Id": "console-dev-b"}

        for dev_id, src_id in (
            ("console-dev-a", "console-biz-a"),
            ("console-dev-b", "console-biz-b"),
        ):
            console_request(
                record,
                "/api/sync-authorize",
                {
                    "device_id": dev_id,
                    "source_device_id": src_id,
                    "travel_id": travel_id,
                    "branch_id": branch_id,
                },
            )
            wait_sync_idle(record)

        def create_cmd(src_id: str, op_id: str, eid: str, exp_rev: str, cents: int, title: str):
            return json.dumps(
                {
                    "profile": "p1-host-control-1",
                    "kind": "expense.create",
                    "operation": {
                        "dataset_id": dataset_id,
                        "source_device_id": src_id,
                        "operation_id": op_id,
                    },
                    "target": {"travel_id": travel_id, "branch_id": branch_id, "entity_id": eid},
                    "expected_revision_id": exp_rev,
                    "payload": {
                        "title": title,
                        "amount_cents": cents,
                        "currency": "CNY",
                        "paid_on": None,
                        "category": "meal",
                        "day": None,
                        "activity_id": None,
                        "notes": "console-test",
                        "receipt_ids": [],
                        "allow_shared_receipts": False,
                        "budget_item_id": None,
                        "settles_budget": False,
                    },
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")

        st_a, res_a = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=create_cmd("console-biz-a", "op-con-a", "exp-con-a", head_rev, 1500, "豆汁"),
            headers=hdr_a,
        )
        self.assertEqual(st_a, 200)
        v1 = res_a["receipt"]["result_revision_id"]

        st_b, res_b = pinned_https_request(
            host,
            port,
            "POST",
            "/exchange/expense-create",
            expected_cert_sha256=pin,
            raw_body=create_cmd("console-biz-b", "op-con-b", "exp-con-b", v1, 2000, "烤鸭"),
            headers=hdr_b,
        )
        self.assertEqual(st_b, 200)
        v2 = res_b["receipt"]["result_revision_id"]

        # Desktop edits both while both phones are temporarily offline -> 2 deliverable!
        v3 = desktop_edit_amount(
            trip_db, version_id=v2, expense_id="exp-con-a", title="豆汁", amount="18.00"
        )
        v4 = desktop_edit_amount(
            trip_db, version_id=v3, expense_id="exp-con-b", title="烤鸭", amount="24.00"
        )
        snap_before = console_request(record, "/api/state")
        ob_before = snap_before["sync"]["outbound_corrections"]
        self.assertEqual(ob_before["summary"]["deliverable"], 2)
        self.assertEqual(ob_before["summary"]["undeliverable_revoked"], 0)
        self.assertEqual(snap_before["sync"]["trip"]["deliverable_outbound_count"], 2)
        self.assertEqual(snap_before["sync"]["trip"]["revoked_outbound_count"], 0)

        # Revoke Phone A, then desktop edits Phone A's expense again (18.00 -> 22.00).
        time.sleep(0.01)
        console_request(record, "/api/sync-revoke", {"device_id": "console-dev-a"})
        wait_sync_idle(record)
        time.sleep(0.01)
        desktop_edit_amount(
            trip_db, version_id=v4, expense_id="exp-con-a", title="豆汁", amount="22.00"
        )

        snap_rev = console_request(record, "/api/state")
        ob_rev = snap_rev["sync"]["outbound_corrections"]
        self.assertEqual(ob_rev["summary"]["deliverable"], 1)
        self.assertEqual(ob_rev["summary"]["undeliverable_revoked"], 2)
        self.assertEqual(ob_rev["summary"]["undeliverable_revoked_before"], 1)
        self.assertEqual(ob_rev["summary"]["undeliverable_revoked_after"], 1)

        # Stop sync server AND close/reopen console: classification stays accurate while stopped!
        console_request(record, "/api/sync-stop", {})
        wait_sync_idle(record)
        close_console(self.folder)

        record2 = open_console(self.folder, browser=False)
        snap_stopped = console_request(record2, "/api/state")
        self.assertFalse(snap_stopped["sync"]["running"])
        ob_stopped = snap_stopped["sync"]["outbound_corrections"]
        self.assertEqual(ob_stopped["summary"]["deliverable"], 1)
        self.assertEqual(ob_stopped["summary"]["undeliverable_revoked"], 2)
        self.assertEqual(ob_stopped["summary"]["undeliverable_revoked_before"], 1)
        self.assertEqual(ob_stopped["summary"]["undeliverable_revoked_after"], 1)

        # Restart sync server: classification stays exact; revoked Phone A gets 403;
        # newly paired Phone C cannot claim console-biz-a and receives ZERO old corrections.
        console_request(record2, "/api/sync-start", {})
        snap_restarted = wait_sync_idle(record2)
        self.assertTrue(snap_restarted["sync"]["running"])
        ob_restarted = snap_restarted["sync"]["outbound_corrections"]
        self.assertEqual(ob_restarted["summary"]["deliverable"], 1)
        self.assertEqual(ob_restarted["summary"]["undeliverable_revoked"], 2)

        tok_c, host2, port2, pin2 = pair_via_console(
            record2, dev_id="console-dev-c", dev_name="控制台新手机 C"
        )
        hdr_c = {"Authorization": f"Bearer {tok_c}", "X-Device-Id": "console-dev-c"}

        # Attempt to bind Phone C to revoked Phone A's source_device_id fails with clear error.
        console_request(
            record2,
            "/api/sync-authorize",
            {
                "device_id": "console-dev-c",
                "source_device_id": "console-biz-a",
                "travel_id": travel_id,
                "branch_id": branch_id,
            },
        )
        snap_hijack = wait_sync_idle(record2)
        self.assertIn("已归属其他已配对、已撤销或历史未映射设备", snap_hijack.get("error") or "")

        # Authorize Phone C with its own source_device_id -> pulls ZERO old corrections!
        console_request(
            record2,
            "/api/sync-authorize",
            {
                "device_id": "console-dev-c",
                "source_device_id": "console-biz-c",
                "travel_id": travel_id,
                "branch_id": branch_id,
            },
        )
        wait_sync_idle(record2)
        st_pc, pull_c = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_c,
        )
        self.assertEqual(st_pc, 200)
        self.assertEqual(pull_c, {"ok": True, "items": []})

        # Revoked Phone A gets 403; offline Phone B reconnects and receives ONLY its own 2400 patch.
        st_pa, res_pa = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_a,
        )
        self.assertEqual(st_pa, 403)
        self.assertEqual(res_pa["error"], "device_revoked")

        st_pb, pull_b = pinned_https_request(
            host2,
            port2,
            "POST",
            "/exchange/expense-patch/pull",
            expected_cert_sha256=pin2,
            body={},
            headers=hdr_b,
        )
        self.assertEqual(st_pb, 200)
        self.assertEqual(len(pull_b["items"]), 1)
        self.assertEqual(pull_b["items"][0]["entity_id"], "exp-con-b")

        # Inject >1.5 MB of historical outbound rows & grant history: liveness MUST remain True!
        big_raw = json.dumps({"patch": {"amount_cents": 500}, "pad": "y" * 1200})
        with closing(sqlite3.connect(trip_db)) as db:
            db.executemany(
                "INSERT INTO exchange_outbound_operations("
                "dataset_id, source_device_id, operation_id, kind, canonical_profile, "
                "intent_sha256, canonical_intent_json, raw_command_json, expected_revision_id, "
                "source_revision_id, session_id, branch_id, entity_id, "
                "origin_dataset_id, origin_source_device_id, origin_operation_id, "
                "delivery_state, confirmed_mobile_revision_id, confirmed_at, created_at, "
                "updated_at) VALUES (?, 'desktop-device-1', ?, 'expense.patch', "
                "'p1-host-intent-c14n-1', 'deadbeef', '{}', ?, ?, ?, ?, ?, 'exp-con-a', "
                "?, 'console-biz-a', 'op-con-a', 'confirmed', 'm-bulk', "
                "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', "
                "'2026-12-01T00:00:00+00:00')",
                [
                    (
                        dataset_id,
                        f"op-con-bulk-{i:04d}",
                        big_raw,
                        v2,
                        v3,
                        travel_id,
                        branch_id,
                        dataset_id,
                    )
                    for i in range(1200)
                ],
            )
            db.commit()

        with closing(
            sqlite3.connect(self.folder / "lan-sync" / "pairing-state" / "pairing.sqlite")
        ) as pdb:
            pdb.executemany(
                "INSERT INTO device_exchange_grant_history("
                "paired_device_id, device_name, dataset_id, source_device_id, "
                "travel_id, branch_id, grant_version, granted_at, ended_at, end_reason"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'rebound')",
                [
                    (
                        f"con-hist-dev-{i}",
                        f"历史设备 {i} " + ("z" * 400),
                        dataset_id,
                        f"con-hist-biz-{i}",
                        travel_id,
                        branch_id,
                        f"gv-000000000000-{i + 1}",
                        "2026-12-01T00:00:00+00:00",
                        "2026-12-01T00:01:00+00:00",
                    )
                    for i in range(200)
                ],
            )
            pdb.commit()

        snap_huge = console_request(record2, "/api/state")
        self.assertTrue(snap_huge["sync"]["running"])
        ob_huge = snap_huge["sync"]["outbound_corrections"]
        self.assertEqual(ob_huge["summary"]["total"], 1203)
        self.assertEqual(ob_huge["summary"]["deliverable"], 1)
        self.assertEqual(ob_huge["summary"]["undeliverable_revoked"], 2)
        self.assertEqual(ob_huge["summary"]["confirmed"], 1200)
        self.assertTrue(ob_huge["items_truncated"])
        self.assertEqual(len(ob_huge["items"]), 40)
        self.assertLessEqual(len(snap_huge["sync"]["exchange_grant_history"]), 50)
        self.assertEqual(
            {it["classification"] for it in ob_huge["items"][:3]},
            {"deliverable", "undeliverable_revoked"},
        )

        # Duplicate start still sees live service via /control/health; stop still works cleanly.
        console_request(record2, "/api/sync-start", {})
        snap_dup = wait_sync_idle(record2)
        self.assertIn("已在运行", snap_dup.get("error") or "")
        console_request(record2, "/api/sync-stop", {})
        snap_final_stop = wait_sync_idle(record2)
        self.assertFalse(snap_final_stop["sync"]["running"])

    def test_console_runtime_source_preview_backup_retry_reopen_and_switch_isolation(self):
        """Item 13 console HTTP lifecycle (runnable on both WSL and Windows native)."""
        import gzip
        import shutil

        from desktop import backup as d1_backup
        from desktop.runtime import mode as runtime_mode
        from desktop.sync_database import inspect_sync_database

        backend_py = sync_backend_python()
        if backend_py is None:
            self.skipTest("backend Python 3.13+ venv not available")

        fixture_dir = Path(__file__).resolve().parent / "fixtures" / "d1"
        expected = json.loads((fixture_dir / "expected.json").read_text(encoding="utf-8"))
        source_db = self.folder / "normal-app-temp" / "travel.sqlite"
        source_db.parent.mkdir(parents=True, exist_ok=True)
        with (
            gzip.open(fixture_dir / "fictional-trip.sqlite.gz", "rb") as src,
            source_db.open("wb") as dst,
        ):
            shutil.copyfileobj(src, dst)
        # Ensure normal-app exchange tables exist as in a freshly initialized TravelFlow DB.
        with closing(sqlite3.connect(source_db)) as db:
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
                    origin_dataset_id TEXT,
                    origin_source_device_id TEXT,
                    origin_operation_id TEXT,
                    delivery_state TEXT NOT NULL DEFAULT 'unsent',
                    confirmed_mobile_revision_id TEXT,
                    confirmed_effect TEXT,
                    last_error TEXT,
                    last_raw_response_json TEXT,
                    confirmed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (dataset_id, source_device_id, operation_id)
                );
                """
            )
            db.commit()

        fake_runtime = {
            "ready": True,
            "checked_at": 1000,
            "selection": {
                "profile": "application",
                "mode": runtime_mode(),
                "database": str(source_db.resolve()),
                "env_file": str(self.folder / "dummy.env"),
            },
            "services": [
                {
                    "role": "backend",
                    "port": 18900,
                    "database": str(source_db.resolve()),
                    "healthy": True,
                },
                {"role": "frontend", "port": 18901, "healthy": True},
            ],
        }

        console = Console(self.folder)
        console.active = self.folder / "instances" / "fake-app"

        def wait_idle(c: Console, timeout: float = 30.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snap = c.snapshot()
                if not snap.get("busy"):
                    return snap
                time.sleep(0.05)
            self.fail("console stayed busy")

        with patch("desktop.console.current", return_value=fake_runtime):
            snap0 = console.snapshot()
            rt_src = snap0["sync"]["runtime_source"]
            self.assertTrue(rt_src["available"])
            self.assertEqual(rt_src["database"], str(source_db.resolve()))
            self.assertEqual(rt_src["status"], "unenabled")
            self.assertTrue(rt_src["can_enable"])

            # 1. Preview with occupied backup_dir -> backup fails cleanly, DB stays unenabled!
            bad_dir = self.folder / "occupied-backup"
            bad_dir.mkdir()
            (bad_dir / "keep.txt").write_text("keep", encoding="utf-8")
            console.submit(
                "sync-preview-source",
                {
                    "travel_id": expected["session"],
                    "branch_id": expected["fork_branch"],
                    "backup_dir": str(bad_dir),
                },
            )
            snap_prev_bad = wait_idle(console)
            self.assertIsNone(snap_prev_bad["error"])
            prev_bad = snap_prev_bad["sync"]["source_preview"]
            self.assertIsNotNone(prev_bad)
            self.assertEqual(prev_bad["backup_location"], str(bad_dir.resolve()))

            console.submit(
                "sync-enable-source",
                {"confirmation": prev_bad["confirmation"], "allow_restored_copy": False},
            )
            snap_fail = wait_idle(console)
            self.assertIn("启用前备份失败", snap_fail["error"] or "")
            self.assertEqual(inspect_sync_database(source_db)["status"], "unenabled")
            self.assertEqual(snap_fail["sync"]["source_mode"], "isolated")

            # 2. Retry with a fresh backup dir -> preview -> confirm -> succeeds & verifies backup!
            good_dir = self.folder / "verified-source-backup"
            console.submit(
                "sync-preview-source",
                {
                    "travel_id": expected["session"],
                    "branch_id": expected["fork_branch"],
                    "backup_dir": str(good_dir),
                },
            )
            snap_prev_ok = wait_idle(console)
            prev_ok = snap_prev_ok["sync"]["source_preview"]
            console.submit(
                "sync-enable-source",
                {"confirmation": prev_ok["confirmation"], "allow_restored_copy": False},
            )
            snap_en = wait_idle(console)
            self.assertIsNone(snap_en["error"])
            self.assertEqual(snap_en["sync"]["source_mode"], "runtime_source")
            self.assertEqual(snap_en["sync"]["source_database"], str(source_db.resolve()))
            self.assertEqual(snap_en["sync"]["pre_enable_backup"]["path"], str(good_dir.resolve()))
            d1_backup.verify_backup(good_dir)
            ds_source = snap_en["sync"]["trip"]["dataset_id"]
            self.assertEqual(snap_en["sync"]["trip"]["branch_id"], expected["fork_branch"])

            # 3. Start sync on enabled source DB, pair & authorize mobile client!
            console.submit("sync-start", {"bind_host": "127.0.0.1", "port": 0})
            snap_run = wait_idle(console)
            self.assertIsNone(snap_run["error"])
            self.assertTrue(snap_run["sync"]["running"])
            bundle = snap_run["sync"]["pairing"]
            self.assertEqual(bundle["trip"]["dataset_id"], ds_source)
            host, port, pin = bundle["lan_host"], int(bundle["lan_port"]), bundle["cert_sha256"]

            nonce = "nonce-item13-win-wsl"
            st_r, req = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": bundle["pairing_session_id"],
                    "pairing_code": bundle["pairing_code"],
                    "device_id": "item13-con-dev-1",
                    "device_name": "双端测试手机",
                    "client_nonce": nonce,
                },
            )
            self.assertEqual(st_r, 200)
            sas = compute_sas_code(
                pairing_code=bundle["pairing_code"],
                cert_sha256=pin,
                pairing_session_id=bundle["pairing_session_id"],
                device_id="item13-con-dev-1",
                client_nonce=nonce,
                server_nonce=req["server_nonce"],
            )
            console.submit("sync-approve", {"request_id": req["request_id"], "sas_code": sas})
            wait_idle(console)
            st_c, comp = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/complete",
                expected_cert_sha256=pin,
                body={
                    "request_id": req["request_id"],
                    "device_id": "item13-con-dev-1",
                    "client_nonce": nonce,
                    "sas_code": sas,
                },
            )
            self.assertEqual(st_c, 200)
            hdr = {
                "Authorization": f"Bearer {comp['device_token']}",
                "X-Device-Id": "item13-con-dev-1",
            }
            console.submit(
                "sync-authorize",
                {
                    "device_id": "item13-con-dev-1",
                    "source_device_id": "item13-con-biz-1",
                    "travel_id": expected["session"],
                    "branch_id": expected["fork_branch"],
                },
            )
            wait_idle(console)

            st_cr, res_cr = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=json.dumps(
                    {
                        "profile": "p1-host-control-1",
                        "kind": "expense.create",
                        "operation": {
                            "dataset_id": ds_source,
                            "source_device_id": "item13-con-biz-1",
                            "operation_id": "op-con-src-1",
                        },
                        "target": {
                            "travel_id": expected["session"],
                            "branch_id": expected["fork_branch"],
                            "entity_id": "exp-con-src-1",
                        },
                        "expected_revision_id": expected["fork_versions"][-1],
                        "payload": {
                            "title": "虚构车票",
                            "amount_cents": 1723,
                            "currency": "CNY",
                            "paid_on": None,
                            "category": "transport",
                            "day": None,
                            "activity_id": None,
                            "notes": "item13-cross-platform",
                            "receipt_ids": [],
                            "allow_shared_receipts": False,
                            "budget_item_id": None,
                            "settles_budget": False,
                        },
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers=hdr,
            )
            self.assertEqual(st_cr, 200)
            self.assertTrue(res_cr["ok"])
            v_created = res_cr["receipt"]["result_revision_id"]

            # Desktop edits mobile-created expense via real FastAPI route -> queues outbound patch!
            dummy_env = self.folder / "fictional-backend.env"
            dummy_env.write_text(
                "LLM_PROVIDER=ollama\nSEARCH_PROVIDER=tavily\nSEARCH_API_KEY=test-only\n",
                encoding="utf-8",
            )
            edit_script = "\n".join(
                [
                    "import os, sys",
                    "from pathlib import Path",
                    "os.environ['SESSION_DB_PATH'] = sys.argv[1]",
                    "os.environ['APP_ENV_FILE'] = sys.argv[4]",
                    "os.environ['LLM_PROVIDER'] = 'ollama'",
                    "os.environ['SEARCH_PROVIDER'] = 'tavily'",
                    "os.environ['SEARCH_API_KEY'] = 'test-only'",
                    "sys.path.insert(0, str(Path(sys.argv[2]).resolve()))",
                    "from fastapi.testclient import TestClient",
                    "from app.main import app",
                    "with TestClient(app) as c:",
                    "    p = {",
                    "        'title': '虚构车票',",
                    "        'amount': '21.50',",
                    "        'category': 'transport',",
                    "        'notes': 'item13-cross-platform',",
                    "    }",
                    "    url = f'/api/versions/{sys.argv[3]}/expenses/exp-con-src-1'",
                    "    r = c.put(url, json=p)",
                    "    assert r.status_code == 200, r.text",
                ]
            )
            repo_root = Path(__file__).resolve().parents[2]
            edit_res = subprocess.run(
                [
                    str(backend_py),
                    "-c",
                    edit_script,
                    str(source_db.resolve()),
                    str(repo_root / "backend"),
                    v_created,
                    str(dummy_env.resolve()),
                ],
                cwd=str(self.folder),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(edit_res.returncode, 0, edit_res.stderr or edit_res.stdout)

            # Mobile pulls and confirms the desktop outbound correction!
            st_pl, pull_res = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/pull",
                expected_cert_sha256=pin,
                body={},
                headers=hdr,
            )
            self.assertEqual(st_pl, 200)
            self.assertEqual(len(pull_res["items"]), 1)
            p_item = pull_res["items"][0]
            st_cf, cf_res = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-patch/confirm",
                expected_cert_sha256=pin,
                body={
                    "ok": True,
                    "replayed": False,
                    "state": "committed",
                    "receipt": {
                        "operation": {
                            "dataset_id": p_item["dataset_id"],
                            "source_device_id": p_item["source_device_id"],
                            "operation_id": p_item["operation_id"],
                        },
                        "kind": "expense.patch",
                        "canonical_profile": "p1-host-intent-c14n-1",
                        "intent_sha256": p_item["intent_sha256"],
                        "effect": "changed",
                        "result_revision_id": "m-con-rev-2",
                        "synced_desktop_revision_id": p_item["source_revision_id"],
                        "travel_id": expected["session"],
                        "branch_id": expected["fork_branch"],
                        "entity_id": "exp-con-src-1",
                        "origin_direction": "received",
                    },
                },
                headers=hdr,
            )
            self.assertEqual(st_cf, 200)
            self.assertTrue(cf_res["confirmed"])

            console.submit("sync-stop", {})
            wait_idle(console)

        # Verify SQLite ledger, receipts, and outbound correction queue directly!
        with closing(sqlite3.connect(source_db)) as db:
            db.row_factory = sqlite3.Row
            rcpt_count = db.execute(
                "SELECT COUNT(*) FROM exchange_operation_receipts WHERE branch_id = ?",
                (expected["fork_branch"],),
            ).fetchone()[0]
            out_states = [
                row[0]
                for row in db.execute(
                    "SELECT delivery_state FROM exchange_outbound_operations WHERE branch_id = ?",
                    (expected["fork_branch"],),
                ).fetchall()
            ]
        self.assertEqual(rcpt_count, 1)
        self.assertEqual(out_states, ["confirmed"])

        # 4. Reopen a brand-new Console (no running app): still points to source_db & backup!
        reopened = Console(self.folder)
        snap_re = reopened.snapshot()
        self.assertEqual(snap_re["sync"]["source_mode"], "runtime_source")
        self.assertEqual(snap_re["sync"]["source_database"], str(source_db.resolve()))
        self.assertEqual(snap_re["sync"]["pre_enable_backup"]["path"], str(good_dir.resolve()))
        self.assertEqual(snap_re["sync"]["trip"]["dataset_id"], ds_source)
        self.assertEqual(snap_re["sync"]["trip"]["paid_cents"], 2150)
        self.assertEqual(snap_re["sync"]["trip"]["confirmed_outbound_count"], 1)
        self.assertEqual(snap_re["sync"]["trip"]["pending_outbound_count"], 0)

        # 5. Switch back to isolated entry -> old source grant gets 403 and isolated works!
        reopened.submit("sync-switch-source", {"source_mode": "isolated"})
        snap_sw = wait_idle(reopened)
        self.assertIsNone(snap_sw["error"])
        self.assertEqual(snap_sw["sync"]["source_mode"], "isolated")

        reopened.submit("sync-start", {})
        snap_iso = wait_idle(reopened)
        self.assertTrue(snap_iso["sync"]["running"])
        try:
            self.assertEqual(snap_iso["sync"]["exchange_grants"][0]["other_dataset"], True)
            st_rej, body_rej = pinned_https_request(
                snap_iso["sync"]["lan_host"],
                int(snap_iso["sync"]["lan_port"]),
                "GET",
                "/exchange/scope",
                expected_cert_sha256=pin,
                headers=hdr,
            )
            self.assertEqual(st_rej, 403)
            self.assertEqual(body_rej["error"], "exchange_not_authorized")
        finally:
            reopened.submit("sync-stop", {})
            wait_idle(reopened)

    def test_console_lock_held_and_handoff_detection_guards(self):
        """Cross-platform (WSL + Windows native) guard for server.lock and kind=handoff."""
        import gzip
        import shutil

        from desktop.lan_sync import _is_state_dir_locked, sync_backend_python
        from desktop.runtime import mode as runtime_mode
        from desktop.sync_database import inspect_sync_database

        backend_py = sync_backend_python()
        if backend_py is None:
            self.skipTest("backend Python 3.13+ venv not available")

        fixture_dir = Path(__file__).resolve().parent / "fixtures" / "d1"
        expected = json.loads((fixture_dir / "expected.json").read_text(encoding="utf-8"))
        source_db = self.folder / "lock-src-app" / "travel.sqlite"
        source_db.parent.mkdir(parents=True, exist_ok=True)
        with (
            gzip.open(fixture_dir / "fictional-trip.sqlite.gz", "rb") as src,
            source_db.open("wb") as dst,
        ):
            shutil.copyfileobj(src, dst)
        with closing(sqlite3.connect(source_db)) as db:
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
                    origin_dataset_id TEXT,
                    origin_source_device_id TEXT,
                    origin_operation_id TEXT,
                    delivery_state TEXT NOT NULL DEFAULT 'unsent',
                    confirmed_mobile_revision_id TEXT,
                    confirmed_effect TEXT,
                    last_error TEXT,
                    last_raw_response_json TEXT,
                    confirmed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (dataset_id, source_device_id, operation_id)
                );
                """
            )
            db.commit()

        def make_runtime(db_path: Path) -> dict:
            return {
                "ready": True,
                "checked_at": 1000,
                "selection": {
                    "profile": "application",
                    "mode": runtime_mode(),
                    "database": str(db_path.resolve()),
                    "env_file": str(self.folder / "dummy.env"),
                },
                "services": [
                    {
                        "role": "backend",
                        "port": 18910,
                        "database": str(db_path.resolve()),
                        "healthy": True,
                    },
                    {"role": "frontend", "port": 18911, "healthy": True},
                ],
            }

        def wait_idle(c: Console, timeout: float = 30.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snap = c.snapshot()
                if not snap.get("busy"):
                    return snap
                time.sleep(0.05)
            self.fail("console stayed busy")

        console = Console(self.folder)
        console.active = self.folder / "instances" / "fake-app"

        # 1. Start real sync server on isolated handoff DB -> creates handoff DB & acquires lock.
        console.submit("sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap_iso_run = wait_idle(console)
        self.assertTrue(snap_iso_run["sync"]["running"])
        self.assertTrue(_is_state_dir_locked(console.sync.pairing_dir))
        handoff_db = Path(snap_iso_run["sync"]["trip_db"])

        try:
            # 2. If running app opens handoff DB (kind=handoff, status=enabled), inspect & preview
            #    must reject immediately and direct to the isolated-trip entry!
            raw_h = inspect_sync_database(handoff_db)
            self.assertEqual(raw_h["kind"], "handoff")
            self.assertEqual(raw_h["status"], "enabled")
            with patch("desktop.console.current", return_value=make_runtime(handoff_db)):
                snap_h = console.snapshot()
                rt_h = snap_h["sync"]["runtime_source"]
                self.assertEqual(rt_h["kind"], "handoff")
                self.assertEqual(rt_h["status"], "handoff")
                self.assertTrue(rt_h["is_handoff"])
                self.assertFalse(rt_h["can_enable"])
                self.assertIn("隔离测试旅行", rt_h["reason"] or "")

                console.submit(
                    "sync-preview-source",
                    {
                        "travel_id": snap_iso_run["sync"]["trip"]["travel_id"],
                        "branch_id": snap_iso_run["sync"]["trip"]["branch_id"],
                    },
                )
                snap_h_prev = wait_idle(console)
                self.assertIn("隔离测试旅行", snap_h_prev["error"] or "")
                self.assertIsNone(snap_h_prev["sync"]["source_preview"])

            # 3. With a second Console (no _proc handle) and /control/health returning None while
            #    the real sync server still holds server.lock, BOTH enable & switch MUST fail!
            console2 = Console(self.folder)
            console2.active = self.folder / "instances" / "fake-app"
            with patch("desktop.console.current", return_value=make_runtime(source_db)):
                console2.submit(
                    "sync-preview-source",
                    {
                        "travel_id": expected["session"],
                        "branch_id": expected["fork_branch"],
                    },
                )
                snap_prev = wait_idle(console2)
                self.assertIsNone(snap_prev["error"])
                prev_tok = snap_prev["sync"]["source_preview"]["confirmation"]

                orig_call = console2.sync._control_call

                def drop_health(method, path, body=None, *, timeout=4.0):
                    if path == "/control/health":
                        return None
                    return orig_call(method, path, body, timeout=timeout)

                with patch.object(console2.sync, "_control_call", side_effect=drop_health):
                    snap_locked = console2.snapshot()
                    self.assertFalse(snap_locked["sync"]["running"])
                    self.assertTrue(snap_locked["sync"]["service_lock_held"])
                    self.assertTrue(snap_locked["sync"]["service_stop_unverified"])

                    console2.submit(
                        "sync-enable-source",
                        {"confirmation": prev_tok, "allow_restored_copy": False},
                    )
                    snap_en_blocked = wait_idle(console2)
                    self.assertIn("无法确认旧同步服务已完全停止", snap_en_blocked["error"] or "")
                    self.assertEqual(inspect_sync_database(source_db)["status"], "unenabled")
                    self.assertEqual(snap_en_blocked["sync"]["source_mode"], "isolated")

                    console2.submit("sync-switch-source", {"source_mode": "isolated"})
                    snap_sw_blocked = wait_idle(console2)
                    self.assertIn("无法确认旧同步服务已完全停止", snap_sw_blocked["error"] or "")
        finally:
            console.submit("sync-stop", {})
            wait_idle(console)

        # 4. Once real service is cleanly stopped (lock released), enable & switch succeed!
        self.assertFalse(_is_state_dir_locked(console.sync.pairing_dir))
        with patch("desktop.console.current", return_value=make_runtime(source_db)):
            console2.submit(
                "sync-enable-source",
                {"confirmation": prev_tok, "allow_restored_copy": False},
            )
            snap_en_ok = wait_idle(console2)
            self.assertIsNone(snap_en_ok["error"])
            self.assertEqual(snap_en_ok["sync"]["source_mode"], "runtime_source")
            self.assertEqual(inspect_sync_database(source_db)["status"], "enabled")

            console2.submit("sync-switch-source", {"source_mode": "isolated"})
            snap_sw_ok = wait_idle(console2)
            self.assertIsNone(snap_sw_ok["error"])
            self.assertEqual(snap_sw_ok["sync"]["source_mode"], "isolated")

    def test_console_source_v020_candidate_toggle_reopen_switch_and_receipt_recovery(self):
        """Item 17: v0.2.0-candidate.2 toggle on source DB, reopen, switch & 0.1.0 recovery."""
        import gzip
        import shutil

        from desktop.lan_sync import sync_backend_python
        from desktop.runtime import mode as runtime_mode

        backend_py = sync_backend_python()
        if backend_py is None:
            self.skipTest("backend Python 3.13+ venv not available")

        fixture_dir = Path(__file__).resolve().parent / "fixtures" / "d1"
        expected = json.loads((fixture_dir / "expected.json").read_text(encoding="utf-8"))
        repo_root = Path(__file__).resolve().parents[2]

        def seed_normal_source_db(dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with (
                gzip.open(fixture_dir / "fictional-trip.sqlite.gz", "rb") as src,
                dest.open("wb") as dst,
            ):
                shutil.copyfileobj(src, dst)
            with closing(sqlite3.connect(dest)) as db:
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
                        origin_dataset_id TEXT,
                        origin_source_device_id TEXT,
                        origin_operation_id TEXT,
                        delivery_state TEXT NOT NULL DEFAULT 'unsent',
                        confirmed_mobile_revision_id TEXT,
                        confirmed_effect TEXT,
                        last_error TEXT,
                        last_raw_response_json TEXT,
                        confirmed_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (dataset_id, source_device_id, operation_id)
                    );
                    """
                )
                db.commit()

        source_db_a = self.folder / "v020-src-a" / "travel.sqlite"
        source_db_b = self.folder / "v020-src-b" / "travel.sqlite"
        seed_normal_source_db(source_db_a)
        seed_normal_source_db(source_db_b)
        dummy_env = self.folder / "v020.env"
        dummy_env.write_text(
            "LLM_PROVIDER=ollama\nSEARCH_PROVIDER=tavily\nSEARCH_API_KEY=test-only\n",
            encoding="utf-8",
        )

        def make_runtime(db_path: Path) -> dict:
            return {
                "ready": True,
                "checked_at": 1000,
                "selection": {
                    "profile": "application",
                    "mode": runtime_mode(),
                    "database": str(db_path.resolve()),
                    "env_file": str(dummy_env.resolve()),
                },
                "services": [
                    {
                        "role": "backend",
                        "port": 18920,
                        "database": str(db_path.resolve()),
                        "healthy": True,
                    },
                    {"role": "frontend", "port": 18921, "healthy": True},
                ],
            }

        def wait_idle(c: Console, timeout: float = 30.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snap = c.snapshot()
                if not snap.get("busy"):
                    return snap
                time.sleep(0.05)
            self.fail("console stayed busy")

        def run_desktop_itinerary_advance(db_path: Path, version_id: str) -> str:
            """Advance branch head via normal FastAPI itinerary activity edit (R0 -> R1)."""
            script = "\n".join(
                [
                    "import json, os, sqlite3, sys",
                    "from pathlib import Path",
                    "db_path, backend_dir, vid, env_path = sys.argv[1:5]",
                    "os.environ['SESSION_DB_PATH'] = db_path",
                    "os.environ['APP_ENV_FILE'] = env_path",
                    "os.environ['LLM_PROVIDER'] = 'ollama'",
                    "os.environ['SEARCH_PROVIDER'] = 'tavily'",
                    "os.environ['SEARCH_API_KEY'] = 'test-only'",
                    "sys.path.insert(0, str(Path(backend_dir).resolve()))",
                    "from fastapi.testclient import TestClient",
                    "from app.main import app",
                    "con = sqlite3.connect(db_path)",
                    "row = con.execute(",
                    "    'SELECT itinerary FROM plans WHERE version_id=?', (vid,)",
                    ").fetchone()",
                    "itin = json.loads(row[0])",
                    "con.close()",
                    "day = itin['days'][0]",
                    "act = dict(day['activities'][0])",
                    "act['title'] = '桌面新增行程调整'",
                    "dn, aid = day['day'], act['id']",
                    "url = f'/api/versions/{vid}/days/{dn}/activities/{aid}'",
                    "with TestClient(app) as cli:",
                    "    r = cli.put(url, json={'activity': act})",
                    "    assert r.status_code == 200, (r.status_code, r.text)",
                    "    body = r.json()",
                    "    print('NEW_VER=' + str(body.get('version_id') or body['version']['id']))",
                ]
            )
            res = subprocess.run(
                [
                    str(backend_py),
                    "-c",
                    script,
                    str(db_path.resolve()),
                    str(repo_root / "backend"),
                    version_id,
                    str(dummy_env.resolve()),
                ],
                cwd=str(self.folder),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            for line in reversed(res.stdout.splitlines()):
                if line.startswith("NEW_VER="):
                    return line.split("=", 1)[1].strip()
            self.fail(f"missing NEW_VER in stdout: {res.stdout!r}")

        console = Console(self.folder)
        console.active = self.folder / "instances" / "v020-app"

        # 1. Isolated mode rejects enabling candidate switch & keeps it OFF.
        console.submit("sync-v020-candidate", {"enabled": True})
        snap_iso_rej = wait_idle(console)
        self.assertIn("仅支持在已显式启用的旅行助手原库", snap_iso_rej["error"] or "")
        self.assertFalse(snap_iso_rej["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_iso_rej["sync"]["expense_create_v020_supported"])

        # 2. Preview & enable source_db_a (non-primary fork branch), then simulate an OLD config
        #    file without enable_expense_create_v020 / source_dataset_id -> MUST default to OFF!
        with patch("desktop.console.current", return_value=make_runtime(source_db_a)):
            console.submit(
                "sync-preview-source",
                {"travel_id": expected["session"], "branch_id": expected["fork_branch"]},
            )
            snap_p = wait_idle(console)
            self.assertIsNone(snap_p["error"])
            tok_a = snap_p["sync"]["source_preview"]["confirmation"]

            console.submit(
                "sync-enable-source", {"confirmation": tok_a, "allow_restored_copy": False}
            )
            snap_en = wait_idle(console)
            self.assertIsNone(snap_en["error"])
            self.assertEqual(snap_en["sync"]["source_mode"], "runtime_source")
            self.assertFalse(snap_en["sync"]["expense_create_v020_configured"])
            ds_a = snap_en["sync"]["trip"]["dataset_id"]
            r0_head = snap_en["sync"]["trip"]["head_revision_id"]

        # Strip v0.2.0 keys to simulate a pre-Item-17 sync-config.json (old config defaults OFF).
        cfg_file = console.sync.config_path
        old_cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        old_cfg_data.pop("enable_expense_create_v020", None)
        old_cfg_data.pop("source_dataset_id", None)
        cfg_file.write_text(json.dumps(old_cfg_data, indent=2), encoding="utf-8")

        reopened_old = Console(self.folder)
        snap_old = reopened_old.snapshot()
        self.assertFalse(snap_old["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_old["sync"]["expense_create_v020_enabled"])
        self.assertTrue(snap_old["sync"]["expense_create_v020_supported"])

        # Start sync service from old config -> live server reports OFF, pair + authorize device.
        reopened_old.submit("sync-start", {"bind_host": "127.0.0.1", "port": 0})
        snap_run_off = wait_idle(reopened_old)
        self.assertIsNone(snap_run_off["error"])
        self.assertTrue(snap_run_off["sync"]["running"])
        self.assertFalse(snap_run_off["sync"]["expense_create_v020_enabled"])
        host = snap_run_off["sync"]["lan_host"]
        port = int(snap_run_off["sync"]["lan_port"])
        pin = snap_run_off["sync"]["cert_sha256"]
        bundle = snap_run_off["sync"]["pairing"]
        try:
            # Toggling while running MUST be rejected.
            reopened_old.submit(
                "sync-v020-candidate", {"enabled": True, "source_dataset_id": ds_a}
            )
            snap_busy_rej = wait_idle(reopened_old)
            self.assertIn("同步服务正在运行", snap_busy_rej["error"] or "")
            self.assertFalse(snap_busy_rej["sync"]["expense_create_v020_configured"])
            self.assertFalse(snap_busy_rej["sync"]["expense_create_v020_enabled"])

            # Pair & authorize mobile device (with both snapshot permissions OFF!).
            st_r, r_body = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/request",
                expected_cert_sha256=pin,
                body={
                    "pairing_session_id": bundle["pairing_session_id"],
                    "pairing_code": bundle["pairing_code"],
                    "device_id": "mobile-v020-ui",
                    "device_name": "Pixel Item17",
                    "client_nonce": "nonce-item17-1",
                },
            )
            self.assertEqual(st_r, 200)
            sas = compute_sas_code(
                pairing_session_id=bundle["pairing_session_id"],
                pairing_code=bundle["pairing_code"],
                cert_sha256=pin,
                device_id="mobile-v020-ui",
                client_nonce="nonce-item17-1",
                server_nonce=r_body["server_nonce"],
            )
            reopened_old.submit(
                "sync-approve", {"request_id": r_body["request_id"], "sas_code": sas}
            )
            wait_idle(reopened_old)
            st_c, c_body = pinned_https_request(
                host,
                port,
                "POST",
                "/pair/complete",
                expected_cert_sha256=pin,
                body={
                    "request_id": r_body["request_id"],
                    "device_id": "mobile-v020-ui",
                    "client_nonce": "nonce-item17-1",
                    "sas_code": sas,
                },
            )
            self.assertEqual(st_c, 200)
            auth_hdr = {
                "Authorization": f"Bearer {c_body['device_token']}",
                "X-Device-Id": "mobile-v020-ui",
            }
            reopened_old.submit(
                "sync-authorize",
                {
                    "device_id": "mobile-v020-ui",
                    "source_device_id": "biz-mobile-v020-1",
                    "travel_id": expected["session"],
                    "branch_id": expected["fork_branch"],
                    "can_read_expense_snapshot": False,
                    "can_read_itinerary_snapshot": False,
                },
            )
            snap_auth = wait_idle(reopened_old)
            self.assertIsNone(snap_auth["error"])

            # Verify scope omits capabilities when OFF; record grant_version.
            st_sc0, sc0 = pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/scope",
                expected_cert_sha256=pin,
                headers={**auth_hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
            )
            self.assertEqual(st_sc0, 200)
            self.assertNotIn("capabilities", sc0)
            self.assertFalse(sc0["scope"]["permissions"]["can_read_expense_snapshot"])
            self.assertFalse(sc0["scope"]["permissions"]["can_read_itinerary_snapshot"])
            grant_ver = sc0["scope"]["grant_version"]
        finally:
            reopened_old.submit("sync-stop", {})
            wait_idle(reopened_old)

        # 3. Explicitly enable v0.2.0-candidate.2, start sync, verify live status, reopen console,
        #    and commit an ancestor_append expense after desktop advances branch head R0 -> R1!
        reopened_old.submit(
            "sync-v020-candidate", {"enabled": True, "source_dataset_id": ds_a}
        )
        snap_en_v2 = wait_idle(reopened_old)
        self.assertIsNone(snap_en_v2["error"])
        self.assertTrue(snap_en_v2["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_en_v2["sync"]["expense_create_v020_enabled"])

        r1_head = run_desktop_itinerary_advance(source_db_a, r0_head)
        self.assertNotEqual(r1_head, r0_head)

        reopened_old.submit("sync-start", {})
        snap_run_on = wait_idle(reopened_old)
        self.assertIsNone(snap_run_on["error"])
        self.assertTrue(snap_run_on["sync"]["running"])
        self.assertTrue(snap_run_on["sync"]["expense_create_v020_configured"])
        self.assertTrue(snap_run_on["sync"]["expense_create_v020_enabled"])

        # Reopen a brand-new Console while service is running -> verifies LIVE server status!
        reopened_live = Console(self.folder)
        snap_live = reopened_live.snapshot()
        self.assertTrue(snap_live["sync"]["running"])
        self.assertTrue(snap_live["sync"]["expense_create_v020_configured"])
        self.assertTrue(snap_live["sync"]["expense_create_v020_enabled"])
        self.assertEqual(int(snap_live["sync"]["lan_port"]), port)

        raw_v2_cmd = json.dumps(
            {
                "profile": "p1-host-control-1",
                "kind": "expense.create",
                "operation": {
                    "dataset_id": ds_a,
                    "source_device_id": "biz-mobile-v020-1",
                    "operation_id": "op-item17-ancestor-1",
                },
                "target": {
                    "travel_id": expected["session"],
                    "branch_id": expected["fork_branch"],
                    "entity_id": "exp-item17-ancestor-1",
                },
                "expected_revision_id": r0_head,
                "payload": {
                    "title": "祖先追加地铁票",
                    "amount_cents": 1950,
                    "currency": "CNY",
                    "paid_on": None,
                    "category": "transport",
                    "day": None,
                    "activity_id": None,
                    "notes": "item17",
                    "receipt_ids": [],
                    "allow_shared_receipts": False,
                    "budget_item_id": None,
                    "settles_budget": False,
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        try:
            # Scope advertises 0.2.0-candidate.2 while keeping grant_version & snapshots OFF.
            st_sc1, sc1 = pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/scope",
                expected_cert_sha256=pin,
                headers={**auth_hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
            )
            self.assertEqual(st_sc1, 200)
            self.assertEqual(sc1["scope"]["grant_version"], grant_ver)
            self.assertEqual(
                sc1["capabilities"]["expense_create_versions"],
                ["0.1.0", "0.2.0-candidate.2"],
            )
            self.assertFalse(sc1["scope"]["permissions"]["can_read_expense_snapshot"])
            self.assertFalse(sc1["scope"]["permissions"]["can_read_itinerary_snapshot"])

            # Submit offline expense from stale ancestor R0 -> ancestor_append onto R1 -> R2!
            st_add, add_body = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=raw_v2_cmd,
                headers={
                    **auth_hdr,
                    "X-Exchange-Grant-Version": grant_ver,
                    "X-Exchange-Expense-Create-Version": "0.2.0-candidate.2",
                },
            )
            self.assertEqual(st_add, 200, add_body)
            self.assertEqual(add_body["receipt"]["merge_mode"], "ancestor_append")
            self.assertEqual(add_body["receipt"]["base_revision_id"], r0_head)
            self.assertEqual(add_body["receipt"]["applied_onto_revision_id"], r1_head)
            r2_head = add_body["receipt"]["result_revision_id"]
            committed_sha = add_body["receipt"]["intent_sha256"]
        finally:
            reopened_live.submit("sync-stop", {})
            wait_idle(reopened_live)

        # 4. Reopen Console after stop, explicitly DISABLE candidate, restart & verify live OFF
        #    and Item 16 receipt recovery via 0.1.0 lookup + replay!
        reopened_after_stop = Console(self.folder)
        snap_stopped = reopened_after_stop.snapshot()
        self.assertFalse(snap_stopped["sync"]["running"])
        self.assertTrue(snap_stopped["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_stopped["sync"]["expense_create_v020_enabled"])

        reopened_after_stop.submit(
            "sync-v020-candidate", {"enabled": False, "source_dataset_id": ds_a}
        )
        snap_dis = wait_idle(reopened_after_stop)
        self.assertIsNone(snap_dis["error"])
        self.assertFalse(snap_dis["sync"]["expense_create_v020_configured"])

        reopened_after_stop.submit("sync-start", {})
        snap_run_dis = wait_idle(reopened_after_stop)
        self.assertIsNone(snap_run_dis["error"])
        self.assertTrue(snap_run_dis["sync"]["running"])
        self.assertFalse(snap_run_dis["sync"]["expense_create_v020_enabled"])

        # Reopen again while running with OFF -> verifies live server really disabled it!
        reopened_dis_live = Console(self.folder)
        snap_dis_live = reopened_dis_live.snapshot()
        self.assertTrue(snap_dis_live["sync"]["running"])
        self.assertFalse(snap_dis_live["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_dis_live["sync"]["expense_create_v020_enabled"])

        raw_lookup = json.dumps(
            {
                "profile": "p1-host-query-1",
                "kind": "receipt.lookup",
                "operation": {
                    "dataset_id": ds_a,
                    "source_device_id": "biz-mobile-v020-1",
                    "operation_id": "op-item17-ancestor-1",
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            st_sc2, sc2 = pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/scope",
                expected_cert_sha256=pin,
                headers={**auth_hdr, "X-Exchange-Scope-Version": "0.1.0-candidate.2"},
            )
            self.assertEqual(st_sc2, 200)
            self.assertEqual(sc2["scope"]["grant_version"], grant_ver)
            self.assertNotIn("capabilities", sc2)

            # Candidate lookup rejected with 400 unsupported_contract_version once disabled.
            st_l2, body_l2 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=raw_lookup,
                headers={
                    **auth_hdr,
                    "X-Exchange-Grant-Version": grant_ver,
                    "X-Exchange-Expense-Create-Version": "0.2.0-candidate.2",
                },
            )
            self.assertEqual(st_l2, 400)
            self.assertEqual(body_l2["error"], "unsupported_contract_version")

            # Fallback 0.1.0 receipt lookup recovers committed receipt (Item 16 path)!
            st_l1, body_l1 = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/receipt-lookup",
                expected_cert_sha256=pin,
                raw_body=raw_lookup,
                headers={**auth_hdr, "X-Exchange-Grant-Version": grant_ver},
            )
            self.assertEqual(st_l1, 200)
            self.assertEqual(body_l1["state"], "committed")
            self.assertEqual(body_l1["receipt"]["intent_sha256"], committed_sha)
            self.assertEqual(body_l1["receipt"]["result_revision_id"], r2_head)
            self.assertNotIn("merge_mode", body_l1["receipt"])

            # Exact original bytes replay under 0.1.0 succeeds idempotently (zero duplicates).
            st_rp, body_rp = pinned_https_request(
                host,
                port,
                "POST",
                "/exchange/expense-create",
                expected_cert_sha256=pin,
                raw_body=raw_v2_cmd,
                headers={**auth_hdr, "X-Exchange-Grant-Version": grant_ver},
            )
            self.assertEqual(st_rp, 200)
            self.assertTrue(body_rp["replayed"])
            self.assertEqual(body_rp["receipt"]["result_revision_id"], r2_head)
        finally:
            reopened_dis_live.submit("sync-stop", {})
            wait_idle(reopened_dis_live)

        # 5. Source switching NEVER carries over enabled state:
        #    (a) Enable on source_db_a -> switch to source_db_b -> reset to OFF!
        reopened_dis_live.submit(
            "sync-v020-candidate", {"enabled": True, "source_dataset_id": ds_a}
        )
        snap_re_on = wait_idle(reopened_dis_live)
        self.assertTrue(snap_re_on["sync"]["expense_create_v020_configured"])

        reopened_dis_live.active = self.folder / "instances" / "v020-app"
        with patch("desktop.console.current", return_value=make_runtime(source_db_b)):
            reopened_dis_live.submit(
                "sync-preview-source",
                {"travel_id": expected["session"], "branch_id": expected["fork_branch"]},
            )
            snap_pb = wait_idle(reopened_dis_live)
            self.assertIsNone(snap_pb["error"])
            self.assertTrue(snap_pb["sync"]["source_preview"]["will_switch_source"])
            self.assertTrue(snap_pb["sync"]["source_preview"]["will_reset_v020_candidate"])
            tok_b = snap_pb["sync"]["source_preview"]["confirmation"]

            reopened_dis_live.submit(
                "sync-enable-source", {"confirmation": tok_b, "allow_restored_copy": False}
            )
            snap_enb = wait_idle(reopened_dis_live)
            self.assertIsNone(snap_enb["error"])
            self.assertEqual(snap_enb["sync"]["source_database"], str(source_db_b.resolve()))
            self.assertFalse(snap_enb["sync"]["expense_create_v020_configured"])

        # A delayed request from a tab displaying source A must leave source B off.
        reopened_dis_live.submit(
            "sync-v020-candidate", {"enabled": True, "source_dataset_id": ds_a}
        )
        stale = wait_idle(reopened_dis_live)
        self.assertIn("与页面上次确认的原库不一致", stale["error"] or "")
        self.assertFalse(stale["sync"]["expense_create_v020_configured"])

        reopened_dis_live.submit("sync-start", {})
        snap_run_b = wait_idle(reopened_dis_live)
        self.assertTrue(snap_run_b["sync"]["running"])
        self.assertFalse(snap_run_b["sync"]["expense_create_v020_enabled"])
        try:
            st_b_rej, body_b_rej = pinned_https_request(
                host,
                port,
                "GET",
                "/exchange/scope",
                expected_cert_sha256=pin,
                headers=auth_hdr,
            )
            self.assertEqual(st_b_rej, 403)
            self.assertEqual(body_b_rej["error"], "exchange_not_authorized")
        finally:
            reopened_dis_live.submit("sync-stop", {})
            wait_idle(reopened_dis_live)

        #    (b) Enable on source_db_b -> switch back to isolated -> reset to OFF!
        reopened_dis_live.submit(
            "sync-v020-candidate",
            {"enabled": True, "source_dataset_id": snap_run_b["sync"]["source_dataset_id"]},
        )
        self.assertTrue(wait_idle(reopened_dis_live)["sync"]["expense_create_v020_configured"])

        reopened_dis_live.submit("sync-switch-source", {"source_mode": "isolated"})
        snap_sw_iso = wait_idle(reopened_dis_live)
        self.assertIsNone(snap_sw_iso["error"])
        self.assertEqual(snap_sw_iso["sync"]["source_mode"], "isolated")
        self.assertFalse(snap_sw_iso["sync"]["expense_create_v020_configured"])
        self.assertFalse(snap_sw_iso["sync"]["expense_create_v020_supported"])

        reopened_dis_live.submit("sync-start", {})
        snap_iso_run = wait_idle(reopened_dis_live)
        self.assertTrue(snap_iso_run["sync"]["running"])
        self.assertFalse(snap_iso_run["sync"]["expense_create_v020_enabled"])
        reopened_dis_live.submit("sync-stop", {})
        wait_idle(reopened_dis_live)

        #    (c) Switch from isolated back to source_db_a -> still stays OFF (not resurrected)!
        with patch("desktop.console.current", return_value=make_runtime(source_db_a)):
            reopened_dis_live.submit(
                "sync-preview-source",
                {"travel_id": expected["session"], "branch_id": expected["fork_branch"]},
            )
            snap_pa2 = wait_idle(reopened_dis_live)
            tok_a2 = snap_pa2["sync"]["source_preview"]["confirmation"]
            reopened_dis_live.submit(
                "sync-enable-source", {"confirmation": tok_a2, "allow_restored_copy": False}
            )
            snap_ena2 = wait_idle(reopened_dis_live)
            self.assertIsNone(snap_ena2["error"])
            self.assertEqual(snap_ena2["sync"]["source_database"], str(source_db_a.resolve()))
            self.assertFalse(snap_ena2["sync"]["expense_create_v020_configured"])


if __name__ == "__main__":
    unittest.main()
