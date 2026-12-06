"""Real same-mode coexistence tests for Roadmap Item 10 (application + source sync).

Verifies on temporary normal-application SQLite databases using real `desktop/backend.py serve`
(running `app.main:app` guarded by `desktop.runtime.database_lock`) and real
`desktop.lan_pairing.ForegroundPairingServer(..., allow_source_sync=True)`:

1. Order 1: Normal application starts FIRST -> `enable_source_sync` -> sync server starts SECOND.
2. Order 2: `enable_source_sync` -> sync server starts FIRST -> normal application starts SECOND.
3. Simultaneous startup of normal application and sync server in the same runtime mode.
4. Abnormal exit (`kill()`) of sync server and of normal application, followed by same-mode
   reopen, verifying ownership, ledger totals, receipts, and outbound patch queue consistency.

Safety boundary:
- Uses only pytest `tmp_path` temporary SQLite databases and dummy offline test env files.
- Never touches personal databases or `.env`.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from typing import Any

import httpx
from conftest import FakeLLM, FakeSearch
from fastapi import FastAPI

from app.agents.checkpoint import open_checkpointer
from app.agents.graph import build_graph
from app.api import routes_chat, routes_export, routes_itinerary, routes_session, routes_system
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.storage.database import create_connection
from app.storage.session_store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop import runtime as desktop_runtime  # noqa: E402
from desktop.lan_pairing import (  # noqa: E402
    SCOPE_VERSION_V2,
    ForegroundPairingServer,
    compute_sas_code,
    pinned_https_request,
)
from desktop.sync_database import enable_source_sync, inspect_sync_database  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers: temp normal-app DB creation, real managed backend, and HTTPS client
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def _seed_client(db_path: Path):
    conn = await create_connection(db_path)
    settings = Settings(_env_file=None, amap_api_key=None)
    async with open_checkpointer(db_path) as checkpointer:
        graph = build_graph(FakeLLM(), FakeSearch(), settings=settings, checkpointer=checkpointer)
        app = FastAPI()
        app.state.store = SessionStore(conn)
        app.state.graph = graph
        app.dependency_overrides[get_settings] = lambda: settings
        register_exception_handlers(app)
        for router in (routes_session, routes_chat, routes_itinerary, routes_export, routes_system):
            app.include_router(router.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://seed-app.local",
        ) as client:
            yield client
    await conn.close()


def _create_temp_normal_trip(db_path: Path) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with _seed_client(db_path) as client:
            s = (await client.post("/api/sessions", json={"title": "虚构苏州三日游"})).json()
            tid = s["session"]["id"]
            main_bid = s["branches"][0]["id"]
            v1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "虚构苏州三日游", "session_id": tid, "branch_id": main_bid},
                )
            ).json()["version_id"]
            fork_resp = await client.post(
                f"/api/sessions/{tid}/branches",
                json={
                    "title": "虚构园林备选",
                    "parent_branch_id": main_bid,
                    "fork_version_id": v1,
                },
            )
            assert fork_resp.status_code == 200, fork_resp.text
            fork_bid = next(b["id"] for b in fork_resp.json()["items"] if b["id"] != main_bid)
            exp = await client.post(
                f"/api/versions/{v1}/expenses",
                json={
                    "title": "虚构评弹茶座",
                    "amount": "86.35",
                    "category": "meal",
                    "request_id": "coexist-init-exp",
                },
            )
            assert exp.status_code == 200, exp.text
            return {
                "travel_id": tid,
                "main_branch_id": main_bid,
                "main_head_id": exp.json()["version"]["id"],
                "fork_branch_id": fork_bid,
            }

    return asyncio.run(_run())


def _write_dummy_env_file(env_path: Path) -> Path:
    env_path.write_text(
        "# Temporary test-only config (no real provider keys; never calls external APIs)\n"
        "LLM_PROVIDER=deepseek\n"
        "LLM_API_KEY=test-dummy-offline-key\n"
        "SEARCH_PROVIDER=tavily\n"
        "SEARCH_API_KEY=test-dummy-offline-key\n",
        encoding="utf-8",
    )
    return env_path


_LOCKED_BACKEND_RUNNER = """
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from desktop.runtime import ROOT, database_lock, mode
from desktop.backend import serve

db_path = Path(sys.argv[2]).resolve()
port = int(sys.argv[3])
start_gate = sys.argv[4]

if start_gate:
    gate = Path(start_gate)
    while not gate.exists():
        time.sleep(0.01)

chosen = {
    "profile": "application",
    "mode": mode(),
    "project": str(ROOT),
    "backend_cwd": str(ROOT / "backend"),
    "database": str(db_path),
}
with database_lock(chosen):
    class _Args:
        pass
    args = _Args()
    args.port = port
    serve(args)
"""


class _LiveNormalAppProcess:
    """Real `desktop/backend.py serve` (`app.main:app`) guarded by `database_lock`."""

    def __init__(self, db_path: Path, env_file: Path, *, start_gate: Path | None = None) -> None:
        self.db_path = db_path.resolve()
        self.env_file = env_file.resolve()
        self.port = _free_port()
        self.instance = secrets.token_hex(12)
        self.token = secrets.token_hex(24)
        self.start_gate = start_gate
        self.proc: subprocess.Popen[str] | None = None

    def start(self, *, wait_ready: bool = True) -> dict[str, Any] | None:
        env = {
            **os.environ,
            "APP_ENV_FILE": str(self.env_file),
            "APP_HOST": "127.0.0.1",
            "APP_PORT": str(self.port),
            "SESSION_DB_PATH": str(self.db_path),
            "TRAVELFLOW_RUNTIME_PROFILE": "application",
            "TRAVELFLOW_PROBE_INSTANCE": self.instance,
            "TRAVELFLOW_SERVICE_TOKEN": self.token,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _LOCKED_BACKEND_RUNNER,
                str(REPO_ROOT),
                str(self.db_path),
                str(self.port),
                str(self.start_gate) if self.start_gate is not None else "",
            ],
            cwd=REPO_ROOT / "backend",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if not wait_ready:
            return None
        return self.wait_ready()

    def wait_ready(self, timeout: float = 20.0) -> dict[str, Any]:
        assert self.proc is not None
        deadline = time.monotonic() + timeout
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                out, err = self.proc.communicate(timeout=5)
                raise RuntimeError(
                    f"Normal-app backend exited early ({self.proc.returncode}): {err}\n{out}"
                )
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/_travelflow_runtime",
                    headers={"X-TravelFlow-Control": self.token},
                )
                with opener.open(req, timeout=1.0) as resp:
                    info = json.loads(resp.read().decode("utf-8"))
                    if info.get("instance") == self.instance and info.get("database_opened"):
                        return info
            except Exception:
                pass
            time.sleep(0.05)
        raise TimeoutError("Timed out waiting for live normal-app backend")

    def http_json(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10.0)
        headers: dict[str, str] = {}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def stop_gracefully(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with suppress(Exception):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/_travelflow_shutdown",
                    method="POST",
                    data=b"",
                    headers={"X-TravelFlow-Control": self.token},
                )
                with opener.open(req, timeout=3.0):
                    pass
            try:
                self.proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        self.proc = None

    def kill_abnormally(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        self.proc = None


def _control_call(
    state_dir: Path, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    info = json.loads((state_dir / "control.json").read_text(encoding="utf-8"))
    conn = http.client.HTTPConnection(info["control_host"], info["control_port"], timeout=10.0)
    headers = {"X-Control-Token": info["control_token"]}
    payload: bytes | None = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read(256 * 1024).decode("utf-8"))
    finally:
        conn.close()


def _pair_and_bind(
    *,
    lan_host: str,
    lan_port: int,
    cert_sha256: str,
    state_dir: Path,
    device_id: str,
    source_device_id: str,
    dataset_id: str,
    travel_id: str,
    branch_id: str,
) -> dict[str, Any]:
    code, opened = _control_call(state_dir, "POST", "/control/pairing/open", {"ttl_seconds": 120})
    assert code == 200 and opened["ok"] is True
    sess = opened["pairing_session"]
    nonce = "d" * 32
    code, req = pinned_https_request(
        host=lan_host,
        port=lan_port,
        expected_cert_sha256=cert_sha256,
        method="POST",
        path="/pair/request",
        body={
            "pairing_session_id": sess["pairing_session_id"],
            "pairing_code": sess["pairing_code"],
            "device_id": device_id,
            "device_name": "Coexist Phone",
            "client_nonce": nonce,
        },
    )
    assert code == 200 and req["ok"] is True
    sas = compute_sas_code(
        pairing_code=sess["pairing_code"],
        cert_sha256=cert_sha256,
        pairing_session_id=sess["pairing_session_id"],
        device_id=device_id,
        client_nonce=nonce,
        server_nonce=req["server_nonce"],
    )
    code, approved = _control_call(
        state_dir,
        "POST",
        "/control/pairing/approve",
        {"request_id": req["request_id"], "sas_code": sas},
    )
    assert code == 200 and approved["ok"] is True
    code, done = pinned_https_request(
        host=lan_host,
        port=lan_port,
        expected_cert_sha256=cert_sha256,
        method="POST",
        path="/pair/complete",
        body={
            "request_id": req["request_id"],
            "device_id": device_id,
            "client_nonce": nonce,
            "sas_code": sas,
        },
    )
    assert code == 200 and done["ok"] is True
    code, bound = _control_call(
        state_dir,
        "POST",
        "/control/devices/bind-exchange",
        {
            "device_id": device_id,
            "dataset_id": dataset_id,
            "source_device_id": source_device_id,
            "travel_id": travel_id,
            "branch_id": branch_id,
            "can_write": True,
            "can_lookup_receipt": True,
            "can_read_expense_snapshot": True,
            "can_read_itinerary_snapshot": True,
        },
    )
    assert code == 200 and bound["ok"] is True
    return {
        "device_id": device_id,
        "source_device_id": source_device_id,
        "token": str(done["device_token"]),
        "grant_version": str(bound["grant"]["grant_version"]),
    }


def _mobile_call(
    *,
    lan_host: str,
    lan_port: int,
    cert_sha256: str,
    mobile: dict[str, Any],
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    grant_version: str | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {
        "Authorization": f"Bearer {mobile['token']}",
        "X-Device-Id": mobile["device_id"],
        "X-Exchange-Scope-Version": SCOPE_VERSION_V2,
    }
    if grant_version is not None:
        headers["X-Exchange-Grant-Version"] = grant_version
    return pinned_https_request(
        host=lan_host,
        port=lan_port,
        expected_cert_sha256=cert_sha256,
        method=method,
        path=path,
        body=body,
        headers=headers,
    )


def _expense_create_cmd(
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
) -> dict[str, Any]:
    return {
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
            "category": "meal",
            "day": None,
            "activity_id": None,
            "notes": "同模式共用原库实测",
            "receipt_ids": [],
            "allow_shared_receipts": False,
            "budget_item_id": None,
            "settles_budget": False,
        },
    }


def _confirm_body(item: dict[str, Any], *, mobile_rev: str) -> dict[str, Any]:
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


def _edit_expense_via_live_backend(
    app_proc: _LiveNormalAppProcess, *, branch_id: str, expense_id: str, new_amount: str
) -> dict[str, Any]:
    st, vers = app_proc.http_json("GET", f"/api/branches/{branch_id}/versions")
    assert st == 200, vers
    head_id = vers["items"][-1]["id"]
    st, detail = app_proc.http_json("GET", f"/api/versions/{head_id}")
    assert st == 200, detail
    target = next(e for e in detail["itinerary"]["expenses"] if e["id"] == expense_id)
    st, updated = app_proc.http_json(
        "PUT",
        f"/api/versions/{head_id}/expenses/{expense_id}",
        body={
            "title": target["title"],
            "amount": new_amount,
            "category": target["category"],
            "day": target.get("day"),
            "activity_id": target.get("activity_id"),
            "notes": target.get("notes") or "",
            "receipt_ids": target.get("receipt_ids") or [],
            "budget_item_id": target.get("budget_item_id"),
            "settles_budget": bool(target.get("settles_budget", False)),
        },
    )
    assert st == 200, updated
    return updated


def _read_ledger_and_integrity(db_path: Path, branch_id: str) -> dict[str, Any]:
    with closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    ) as db:
        db.row_factory = sqlite3.Row
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        head = db.execute(
            "SELECT v.id, p.itinerary FROM versions v "
            "JOIN plans p ON p.version_id = v.id "
            "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
            (branch_id,),
        ).fetchone()
        assert head is not None
        expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
        outbound = [
            str(r["delivery_state"])
            for r in db.execute(
                "SELECT delivery_state FROM exchange_outbound_operations "
                "WHERE branch_id = ? ORDER BY created_at, operation_id",
                (branch_id,),
            ).fetchall()
        ]
        return {
            "integrity": str(integrity),
            "head_revision_id": str(head["id"]),
            "total_cents": sum(int(e["amount_cents"]) for e in expenses),
            "outbound_states": outbound,
        }


def _start_sync_subprocess(
    *, state_dir: Path, trip_db: Path, start_gate: Path | None = None
) -> tuple[subprocess.Popen[str], dict[str, Any] | None]:
    runner = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
if sys.argv[4]:
    gate = Path(sys.argv[4])
    while not gate.exists():
        time.sleep(0.01)
from desktop.lan_pairing import main
raise SystemExit(main([
    "serve",
    "--state-dir", sys.argv[2],
    "--bind", "127.0.0.1",
    "--port", "0",
    "--trip-db", sys.argv[3],
    "--allow-source-sync",
]))
"""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            runner,
            str(REPO_ROOT),
            str(state_dir),
            str(trip_db),
            str(start_gate) if start_gate is not None else "",
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if start_gate is not None:
        return proc, None
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line:
        out, err = proc.communicate(timeout=5)
        raise RuntimeError(
            f"Sync subprocess failed to start: rc={proc.returncode} err={err} out={out}"
        )
    return proc, json.loads(line)


# ---------------------------------------------------------------------------
# 1. Same-mode Order 1 (Normal App first -> Enable -> Sync Server second)
# ---------------------------------------------------------------------------


def test_same_mode_order1_app_first_then_enable_and_sync_shared_rw(tmp_path: Path):
    """Normal app starts first -> enable_source_sync -> sync server starts -> shared R/W works."""
    db_path = tmp_path / "order1" / "travel.sqlite"
    db_path.parent.mkdir(mode=0o700)
    trip = _create_temp_normal_trip(db_path)
    env_file = _write_dummy_env_file(tmp_path / "order1.env")
    state_dir = tmp_path / "order1-pairing"

    app_proc = _LiveNormalAppProcess(db_path, env_file)
    app_proc.start()
    try:
        owner_file = db_path.with_name(db_path.name + ".travelflow-owner.json")
        assert owner_file.is_file()
        assert json.loads(owner_file.read_text(encoding="utf-8"))["mode"] == desktop_runtime.mode()

        # Enable source sync while normal app is actively holding database_lock and serving HTTP!
        enabled = enable_source_sync(db_path)
        ds_id = enabled["dataset_id"]

        srv = ForegroundPairingServer(
            state_dir=state_dir,
            bind_host="127.0.0.1",
            port=0,
            trip_db=db_path,
            allow_source_sync=True,
        )
        srv.start()
        try:
            mobile = _pair_and_bind(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                state_dir=state_dir,
                device_id="phone-order1",
                source_device_id="mobile-order1",
                dataset_id=ds_id,
                travel_id=trip["travel_id"],
                branch_id=trip["main_branch_id"],
            )
            gv = mobile["grant_version"]

            # Mobile creates 17.23 -> live normal-app HTTP backend immediately sees 103.58!
            code, created = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-create",
                grant_version=gv,
                body=_expense_create_cmd(
                    dataset_id=ds_id,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-o1-1",
                    travel_id=trip["travel_id"],
                    branch_id=trip["main_branch_id"],
                    entity_id="exp-o1-1",
                    expected_revision_id=trip["main_head_id"],
                    title="平江路苏式面",
                    amount_cents=1723,
                ),
            )
            assert code == 200 and created["ok"] is True

            st, vers = app_proc.http_json("GET", f"/api/branches/{trip['main_branch_id']}/versions")
            assert st == 200
            st, detail = app_proc.http_json("GET", f"/api/versions/{vers['items'][-1]['id']}")
            assert st == 200
            assert sum(e["amount_cents"] for e in detail["itinerary"]["expenses"]) == 8635 + 1723

            # Live normal-app edits 17.23 -> 21.50; mobile pulls & confirms!
            _edit_expense_via_live_backend(
                app_proc,
                branch_id=trip["main_branch_id"],
                expense_id="exp-o1-1",
                new_amount="21.50",
            )
            code, pulled = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-patch/pull",
                grant_version=gv,
                body={},
            )
            assert code == 200 and len(pulled["items"]) == 1
            code, conf = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-patch/confirm",
                grant_version=gv,
                body=_confirm_body(pulled["items"][0], mobile_rev="m-o1-2"),
            )
            assert code == 200 and conf["confirmed"] is True
        finally:
            srv.stop()

        # After stopping sync server, normal app continues working undisturbed!
        st, vers = app_proc.http_json("GET", f"/api/branches/{trip['main_branch_id']}/versions")
        st, added = app_proc.http_json(
            "POST",
            f"/api/versions/{vers['items'][-1]['id']}/expenses",
            body={
                "title": "桌面继续记账",
                "amount": "10.00",
                "category": "meal",
                "request_id": "o1-after-sync-stop",
            },
        )
        assert st == 200
        assert sum(e["amount_cents"] for e in added["itinerary"]["expenses"]) == 8635 + 2150 + 1000
    finally:
        app_proc.stop_gracefully()

    summary = _read_ledger_and_integrity(db_path, trip["main_branch_id"])
    assert summary["integrity"] == "ok"
    assert summary["total_cents"] == 11785
    assert summary["outbound_states"] == ["confirmed"]
    assert _read_ledger_and_integrity(db_path, trip["fork_branch_id"])["total_cents"] == 0


# ---------------------------------------------------------------------------
# 2. Same-mode Order 2 (Sync Server first -> Normal App second)
# ---------------------------------------------------------------------------


def test_same_mode_order2_sync_first_then_app_shared_rw(tmp_path: Path):
    """Enable sync -> sync server starts first -> normal app starts second -> shared R/W works."""
    db_path = tmp_path / "order2" / "travel.sqlite"
    db_path.parent.mkdir(mode=0o700)
    trip = _create_temp_normal_trip(db_path)
    env_file = _write_dummy_env_file(tmp_path / "order2.env")
    state_dir = tmp_path / "order2-pairing"

    enabled = enable_source_sync(db_path)
    ds_id = enabled["dataset_id"]
    owner_file = db_path.with_name(db_path.name + ".travelflow-owner.json")
    assert owner_file.is_file()
    owner_before = json.loads(owner_file.read_text(encoding="utf-8"))
    assert owner_before["profile"] == "application"
    assert owner_before["mode"] == desktop_runtime.mode()

    srv = ForegroundPairingServer(
        state_dir=state_dir,
        bind_host="127.0.0.1",
        port=0,
        trip_db=db_path,
        allow_source_sync=True,
    )
    srv.start()
    try:
        mobile = _pair_and_bind(
            lan_host=srv.bind_host,
            lan_port=srv.lan_port,
            cert_sha256=srv.cert_sha256,
            state_dir=state_dir,
            device_id="phone-order2",
            source_device_id="mobile-order2",
            dataset_id=ds_id,
            travel_id=trip["travel_id"],
            branch_id=trip["main_branch_id"],
        )
        gv = mobile["grant_version"]

        # Start normal app AFTER sync server is already running!
        app_proc = _LiveNormalAppProcess(db_path, env_file)
        app_proc.start()
        try:
            code, created = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-create",
                grant_version=gv,
                body=_expense_create_cmd(
                    dataset_id=ds_id,
                    source_device_id=mobile["source_device_id"],
                    operation_id="op-o2-1",
                    travel_id=trip["travel_id"],
                    branch_id=trip["main_branch_id"],
                    entity_id="exp-o2-1",
                    expected_revision_id=trip["main_head_id"],
                    title="山塘街生煎",
                    amount_cents=1723,
                ),
            )
            assert code == 200 and created["ok"] is True

            _edit_expense_via_live_backend(
                app_proc,
                branch_id=trip["main_branch_id"],
                expense_id="exp-o2-1",
                new_amount="21.50",
            )
            code, pulled = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-patch/pull",
                grant_version=gv,
                body={},
            )
            assert code == 200 and len(pulled["items"]) == 1
            code, conf = _mobile_call(
                lan_host=srv.bind_host,
                lan_port=srv.lan_port,
                cert_sha256=srv.cert_sha256,
                mobile=mobile,
                method="POST",
                path="/exchange/expense-patch/confirm",
                grant_version=gv,
                body=_confirm_body(pulled["items"][0], mobile_rev="m-o2-2"),
            )
            assert code == 200 and conf["confirmed"] is True
        finally:
            app_proc.stop_gracefully()
    finally:
        srv.stop()

    assert json.loads(owner_file.read_text(encoding="utf-8")) == owner_before
    summary = _read_ledger_and_integrity(db_path, trip["main_branch_id"])
    assert summary["integrity"] == "ok"
    assert summary["total_cents"] == 8635 + 2150
    assert summary["outbound_states"] == ["confirmed"]


# ---------------------------------------------------------------------------
# 3. Same-mode Simultaneous Startup + Abnormal Exit & Reopen (both processes)
# ---------------------------------------------------------------------------


def test_same_mode_simultaneous_startup_and_abnormal_exit_reopen(tmp_path: Path):
    """Simultaneous same-mode startup succeeds; hard-killing either process allows clean reopen."""
    db_path = tmp_path / "sim-crash" / "travel.sqlite"
    db_path.parent.mkdir(mode=0o700)
    trip = _create_temp_normal_trip(db_path)
    env_file = _write_dummy_env_file(tmp_path / "sim-crash.env")
    state_dir = tmp_path / "sim-crash-pairing"
    gate = tmp_path / "start.gate"

    enabled = enable_source_sync(db_path)
    ds_id = enabled["dataset_id"]

    # Launch normal-app backend AND sync server subprocess simultaneously behind start gate!
    app_proc = _LiveNormalAppProcess(db_path, env_file, start_gate=gate)
    app_proc.start(wait_ready=False)
    sync_proc, _ = _start_sync_subprocess(state_dir=state_dir, trip_db=db_path, start_gate=gate)
    try:
        gate.write_text("go\n", encoding="utf-8")
        app_info = app_proc.wait_ready(timeout=20.0)
        assert app_info["database"] == str(db_path.resolve())
        assert sync_proc.stdout is not None
        first_line = sync_proc.stdout.readline()
        assert first_line, f"sync stderr={sync_proc.stderr.read() if sync_proc.stderr else ''}"
        sync_info = json.loads(first_line)

        mobile = _pair_and_bind(
            lan_host=sync_info["lan_host"],
            lan_port=int(sync_info["lan_port"]),
            cert_sha256=sync_info["cert_sha256"],
            state_dir=state_dir,
            device_id="phone-sim",
            source_device_id="mobile-sim",
            dataset_id=ds_id,
            travel_id=trip["travel_id"],
            branch_id=trip["main_branch_id"],
        )
        gv = mobile["grant_version"]

        code, created = _mobile_call(
            lan_host=sync_info["lan_host"],
            lan_port=int(sync_info["lan_port"]),
            cert_sha256=sync_info["cert_sha256"],
            mobile=mobile,
            method="POST",
            path="/exchange/expense-create",
            grant_version=gv,
            body=_expense_create_cmd(
                dataset_id=ds_id,
                source_device_id=mobile["source_device_id"],
                operation_id="op-sim-1",
                travel_id=trip["travel_id"],
                branch_id=trip["main_branch_id"],
                entity_id="exp-sim-1",
                expected_revision_id=trip["main_head_id"],
                title="同启离线记账",
                amount_cents=1723,
            ),
        )
        assert code == 200 and created["ok"] is True

        # --- Abnormal exit #1: hard-kill sync server; normal app continues & edits amount! ---
        sync_proc.kill()
        sync_proc.wait(timeout=10.0)
        sync_proc = None

        _edit_expense_via_live_backend(
            app_proc,
            branch_id=trip["main_branch_id"],
            expense_id="exp-sim-1",
            new_amount="21.50",
        )

        # Reopen sync server in same mode -> preserves dataset_id, delivers queued 21.50 patch!
        sync_proc, sync_info2 = _start_sync_subprocess(state_dir=state_dir, trip_db=db_path)
        assert sync_info2 is not None
        code, pulled = _mobile_call(
            lan_host=sync_info2["lan_host"],
            lan_port=int(sync_info2["lan_port"]),
            cert_sha256=sync_info2["cert_sha256"],
            mobile=mobile,
            method="POST",
            path="/exchange/expense-patch/pull",
            grant_version=gv,
            body={},
        )
        assert code == 200 and len(pulled["items"]) == 1
        code, conf = _mobile_call(
            lan_host=sync_info2["lan_host"],
            lan_port=int(sync_info2["lan_port"]),
            cert_sha256=sync_info2["cert_sha256"],
            mobile=mobile,
            method="POST",
            path="/exchange/expense-patch/confirm",
            grant_version=gv,
            body=_confirm_body(pulled["items"][0], mobile_rev="m-sim-2"),
        )
        assert code == 200 and conf["confirmed"] is True

        # --- Abnormal exit #2: hard-kill normal app; sync server continues & accepts expense! ---
        app_proc.kill_abnormally()

        cur_head = _read_ledger_and_integrity(db_path, trip["main_branch_id"])["head_revision_id"]
        code, created2 = _mobile_call(
            lan_host=sync_info2["lan_host"],
            lan_port=int(sync_info2["lan_port"]),
            cert_sha256=sync_info2["cert_sha256"],
            mobile=mobile,
            method="POST",
            path="/exchange/expense-create",
            grant_version=gv,
            body=_expense_create_cmd(
                dataset_id=ds_id,
                source_device_id=mobile["source_device_id"],
                operation_id="op-sim-2",
                travel_id=trip["travel_id"],
                branch_id=trip["main_branch_id"],
                entity_id="exp-sim-2",
                expected_revision_id=cur_head,
                title="应用异常退出后手机新增",
                amount_cents=600,
            ),
        )
        assert code == 200 and created2["ok"] is True

        # Reopen normal app in same mode -> re-acquires lock & immediately reads new 6.00 expense!
        app_proc2 = _LiveNormalAppProcess(db_path, env_file)
        app_proc2.start()
        try:
            st, vers = app_proc2.http_json(
                "GET", f"/api/branches/{trip['main_branch_id']}/versions"
            )
            assert st == 200
            st, detail = app_proc2.http_json("GET", f"/api/versions/{vers['items'][-1]['id']}")
            assert st == 200
            assert sum(e["amount_cents"] for e in detail["itinerary"]["expenses"]) == (
                8635 + 2150 + 600
            )
        finally:
            app_proc2.stop_gracefully()
    finally:
        app_proc.stop_gracefully()
        if sync_proc is not None:
            with suppress(Exception):
                _control_call(state_dir, "POST", "/control/stop", {})
            try:
                sync_proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                sync_proc.kill()
                sync_proc.wait(timeout=5.0)

    assert inspect_sync_database(db_path)["dataset_id"] == ds_id
    summary = _read_ledger_and_integrity(db_path, trip["main_branch_id"])
    assert summary["integrity"] == "ok"
    assert summary["total_cents"] == 8635 + 2150 + 600
    assert summary["outbound_states"] == ["confirmed"]
    assert _read_ledger_and_integrity(db_path, trip["fork_branch_id"])["total_cents"] == 0
