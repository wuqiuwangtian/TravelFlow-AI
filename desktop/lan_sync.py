"""Managed isolated-trip LAN sync controller for the desktop management console.

Reuses desktop.lan_pairing's loopback control plane (/control/*) and
backend/scripts/exchange_trip_handoff.py without introducing non-stdlib
dependencies into the console process or touching personal databases / .env.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import ipaddress
import json
import math
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from desktop.application import python_path as desktop_backend_python
from desktop.outbound_status import classify_outbound_corrections, empty_outbound_summary
from desktop.runtime import ROOT, mode, prepare, write_json
from desktop.sync_database import (
    enable_source_sync,
    inspect_sync_database,
    pre_enable_backups_root,
    validate_sync_database,
)

DEFAULT_PAIRING_TTL_SECONDS = 120
FICTIONAL_TRIP_TITLE = "北京三日游"
EXPENSE_CREATE_V020_VERSION = "0.2.0-candidate.2"
_PAIRING_ERROR_MESSAGES = {
    "sas_mismatch": "核对短码不匹配，请重新确认手机屏幕上的 6 位短码。",
    "request_not_found": "未找到该待审配对请求，可能已过期或服务已重启。",
    "pairing_session_unavailable": "本次配对会话已失效或超时，请重新生成配对资料。",
    "active_device_not_found": "该设备尚未完成配对或已被撤销，无法授权旅行。",
    "exchange_grant_not_found": "该设备尚未授权隔离旅行，请先授权旅行后再调整快照读取权限。",
    "invalid_grant": "旅行授权参数无效，请核对业务设备标识。",
    "source_device_already_bound": (
        "该业务来源设备 ID 已归属其他已配对、已撤销或历史未映射设备；"
        "新配对设备须使用独立的业务来源 ID，避免误投旧设备的更正。"
    ),
    "device_exchange_busy": "该设备当前有正在提交的同步事务，请稍后重试。",
    "unauthorized": "本地同步控制凭据校验失败，请重新启动同步服务。",
}


def sync_backend_python() -> Path | None:
    """Locate a backend Python 3.13+ interpreter without importing backend packages."""
    override = os.environ.get("TRAVELFLOW_SYNC_PYTHON")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None

    rel_bin = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    for candidate in (
        desktop_backend_python(),
        ROOT / "backend" / ".venv" / rel_bin,
    ):
        if candidate.is_file():
            return candidate
    return None


def detect_bind_addresses() -> list[str]:
    """Return loopback plus detected non-link-local IPv4 addresses for binding."""
    found: list[str] = []

    def _add(raw: str) -> None:
        try:
            addr = ipaddress.IPv4Address(raw)
        except ValueError:
            return
        if addr.is_unspecified or addr.is_link_local or addr.is_multicast:
            return
        text = str(addr)
        if text not in found:
            found.append(text)

    # Prefer the primary outbound LAN IPv4 first (no packets transmitted on UDP connect).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            _add(sock.getsockname()[0])
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    _add("127.0.0.1")
    return found


def _validate_ipv4(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"请填写有效的 IPv4 {field_name}。")
    text = raw.strip()
    try:
        addr = ipaddress.IPv4Address(text)
    except ValueError as exc:
        raise ValueError(f"{field_name}必须是有效的 IPv4 地址。") from exc
    if addr.is_unspecified:
        raise ValueError(
            f"{field_name}不能使用 0.0.0.0，请选择明确地址（如本机局域网 IP 或 127.0.0.1）。"
        )
    return str(addr)


def _parse_san_ips(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        tokens = [str(item).strip() for item in raw if str(item).strip()]
    elif isinstance(raw, str):
        tokens = [
            tok.strip()
            for tok in raw.replace("，", ",").replace(" ", ",").split(",")
            if tok.strip()
        ]
    else:
        raise ValueError("附加证书 IP 必须是文本或列表。")
    result: list[str] = []
    for token in tokens:
        validated = _validate_ipv4(token, field_name="附加证书 IP")
        if validated not in result:
            result.append(validated)
    return result


def _validate_port(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    if type(raw) is bool:
        raise ValueError("同步端口必须是 0 或 1–65535 之间的整数。")
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw.isdigit():
            raise ValueError("同步端口必须是 0 或 1–65535 之间的整数。")
        port = int(raw)
    elif isinstance(raw, int):
        port = raw
    else:
        raise ValueError("同步端口必须是 0 或 1–65535 之间的整数。")
    if not 0 <= port <= 65535:
        raise ValueError("同步端口必须是 0 或 1–65535 之间的整数。")
    return port


def _translate_pairing_error(code: int, body: dict[str, Any]) -> str:
    err = str(body.get("error") or "")
    if err in _PAIRING_ERROR_MESSAGES:
        return _PAIRING_ERROR_MESSAGES[err]
    if err.startswith("invalid_state:"):
        return f"当前配对请求状态不可执行该操作（{err.split(':', 1)[1]}）。"
    return f"同步控制操作失败（HTTP {code}：{err or 'unknown'}）。"


def _translate_sync_db_error(raw_error: str) -> str:
    text = str(raw_error or "").strip()
    if text.startswith("sync_pre_enable_backup_failed:"):
        detail = text.split(":", 1)[1].strip()
        return f"启用前备份失败，原库仍保持未启用状态：{detail}"
    if text.startswith("sync_pre_enable_backup_invalid:"):
        detail = text.split(":", 1)[1].strip()
        return f"启用前备份校验未通过，原库仍保持未启用状态：{detail}"
    if text.startswith("sync_owner_mismatch:"):
        detail = text.split(":", 1)[1].strip()
        return f"数据库归属与当前运行方式不符，已拒绝启用同步：{detail}"
    if text == "sync_restored_copy_requires_explicit_confirm":
        return "该数据库为 D1 恢复副本，请先勾选确认分配全新的同步数据集身份后再启用。"
    if text == "sync_identity_mismatch":
        return "该数据库的同步身份文件缺失或与库内记录不符，已拒绝访问，请核对后再试。"
    if text == "sync_not_enabled":
        return "该数据库尚未启用同步；请先在管理页预览目标与备份位置并显式确认启用。"
    if text == "sync_restored_copy_not_enabled":
        return "该恢复副本尚未显式启用同步；请先预览并确认分配独立数据集身份。"
    if text == "cannot_enable_handoff_as_source":
        return (
            "当前旅行助手打开的是隔离测试旅行库（handoff），无需通过原库流程启用同步；"
            "请直接使用或切回已有的隔离测试旅行同步入口。"
        )
    if text == "invalid_sync_database":
        return "该文件不是有效的 TravelFlow 行程数据库，无法启用同步。"
    return text or "原库同步操作失败，已保留原状态。"


def _same_path(left: str | Path | None, right: str | Path | None) -> bool:
    if not left or not right:
        return False
    a, b = str(left), str(right)
    if mode() == "windows-native":
        return a.replace("/", "\\").lower() == b.replace("/", "\\").lower()
    return a == b


def _extract_runtime_application_db(
    runtime: dict[str, Any] | None,
    *,
    runtime_unverified: bool = False,
    state_error: str | None = None,
) -> tuple[Path | None, str | None]:
    """Return the actual database path reported by a verified running `application` instance."""
    if state_error or runtime_unverified:
        return (
            None,
            "当前旅行助手运行状态尚未确认；请先核对并恢复运行状态，再从正在运行的旅行助手读取数据库。",
        )
    if not isinstance(runtime, dict):
        return (
            None,
            "尚未检测到正在运行的旅行助手；请先在上方启动真实应用（application），"
            "或直接使用下方隔离测试旅行入口。",
        )
    if not runtime.get("ready"):
        return None, "旅行助手健康检查尚未通过，请等待运行就绪后再读取实际数据库。"
    profile = (runtime.get("selection") or {}).get("profile")
    if profile != "application":
        return (
            None,
            "当前运行的是隔离体验实例（application-qa）；如需为已有旅行启用同步，"
            "请先以真实应用（application）打开旅行数据库，或直接使用隔离测试旅行入口。",
        )
    services = runtime.get("services") or []
    backend_svc = next(
        (s for s in services if isinstance(s, dict) and s.get("role") == "backend"), None
    )
    raw_db = backend_svc.get("database") if isinstance(backend_svc, dict) else None
    if not isinstance(raw_db, str) or not raw_db.strip():
        return None, "正在运行的后端尚未实报实际数据库路径，暂不能从运行实例启用同步。"
    db_path = Path(raw_db)
    if db_path.is_symlink() or not db_path.is_file():
        return None, f"后端实报的数据库路径不可访问或不存在：{raw_db}"
    try:
        return db_path.resolve(strict=True), None
    except OSError:
        return None, f"无法解析后端实报的数据库路径：{raw_db}"


def inspect_runtime_source(
    runtime: dict[str, Any] | None,
    *,
    runtime_unverified: bool = False,
    state_error: str | None = None,
    active_source_mode: str = "isolated",
    active_source_database: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of the running TravelFlow application's reported database."""
    resolved_db, err = _extract_runtime_application_db(
        runtime, runtime_unverified=runtime_unverified, state_error=state_error
    )
    if resolved_db is None:
        return {
            "available": False,
            "reason": err,
            "database": None,
            "status": None,
            "kind": None,
            "is_handoff": False,
            "enabled": False,
            "can_enable": False,
            "dataset_id": None,
            "copied_from_dataset_id": None,
            "pre_enable_backup": None,
            "default_backup_root": None,
            "trips": [],
            "matches_active_sync_source": False,
        }
    info = inspect_sync_database(resolved_db)
    raw_status = str(info.get("status") or "invalid")
    raw_kind = str(info.get("kind") or "")
    is_handoff = raw_kind == "handoff" or raw_status == "handoff"
    status = "handoff" if is_handoff else raw_status
    trips = _read_available_trips(resolved_db) if status != "invalid" else []
    can_enable = (
        not is_handoff
        and status in ("unenabled", "enable_incomplete", "enabled", "restored_copy")
        and bool(trips)
    )
    reason: str | None = None
    if is_handoff:
        reason = _translate_sync_db_error("cannot_enable_handoff_as_source")
    elif status == "owner_mismatch":
        reason = _translate_sync_db_error(f"sync_owner_mismatch: {info.get('reason') or ''}")
    elif status == "identity_mismatch":
        reason = _translate_sync_db_error("sync_identity_mismatch")
    elif status == "invalid":
        reason = _translate_sync_db_error("invalid_sync_database")
    elif not trips:
        reason = (
            "当前正在使用的数据库中尚无可用的非归档旅行和分支；请先在旅行助手中创建或生成旅行。"
        )
    return {
        "available": True,
        "reason": reason,
        "database": str(resolved_db),
        "status": status,
        "kind": info.get("kind"),
        "is_handoff": is_handoff,
        "enabled": bool(info.get("enabled")),
        "can_enable": can_enable,
        "dataset_id": info.get("dataset_id"),
        "copied_from_dataset_id": info.get("copied_from_dataset_id"),
        "copied_from_database": info.get("copied_from_database"),
        "pre_enable_backup": info.get("pre_enable_backup"),
        "default_backup_root": str(pre_enable_backups_root(resolved_db)),
        "trips": trips,
        "matches_active_sync_source": (
            active_source_mode == "runtime_source"
            and _same_path(active_source_database, resolved_db)
        ),
    }


def _read_cert_sha256(cert_path: Path) -> str | None:
    if not cert_path.is_file():
        return None
    try:
        der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
        return hashlib.sha256(der).hexdigest()
    except (OSError, ValueError):
        return None


def _read_persisted_pairing_db(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not db_path.is_file():
        return [], []
    try:
        with closing(
            sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            devices = [
                dict(row)
                for row in db.execute(
                    "SELECT device_id, device_name, status, paired_at, revoked_at "
                    "FROM paired_devices ORDER BY paired_at, device_id"
                ).fetchall()
            ]
            grant_cols = {
                row[1] for row in db.execute("PRAGMA table_info(device_exchange_grants)").fetchall()
            }
            snap_col = (
                "can_read_expense_snapshot"
                if "can_read_expense_snapshot" in grant_cols
                else "0 AS can_read_expense_snapshot"
            )
            itin_col = (
                "can_read_itinerary_snapshot"
                if "can_read_itinerary_snapshot" in grant_cols
                else "0 AS can_read_itinerary_snapshot"
            )
            gv_col = "grant_version" if "grant_version" in grant_cols else "'' AS grant_version"
            grants = [
                dict(row)
                for row in db.execute(
                    f"SELECT paired_device_id, dataset_id, source_device_id, travel_id, "
                    f"branch_id, can_write, can_lookup_receipt, {snap_col}, {itin_col}, "
                    f"{gv_col}, granted_at "
                    f"FROM device_exchange_grants ORDER BY granted_at, paired_device_id"
                ).fetchall()
            ]
            return devices, grants
    except sqlite3.Error:
        return [], []


def _read_persisted_grant_history(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with closing(
            sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            tables = {
                str(r[0]) for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "device_exchange_grant_history" not in tables:
                return []
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id, paired_device_id, device_name, dataset_id, source_device_id, "
                    "       travel_id, branch_id, grant_version, granted_at, ended_at, "
                    "       end_reason "
                    "FROM device_exchange_grant_history ORDER BY ended_at, id"
                ).fetchall()
            ]
    except sqlite3.Error:
        return []


def _check_bind_available(host: str, port: int) -> None:
    """Verify (host, port) can be bound right now; raise clear Chinese guidance if occupied."""
    if port <= 0:
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as exc:
        winerr = getattr(exc, "winerror", None)
        if exc.errno == errno.EADDRINUSE or winerr == 10048:
            raise RuntimeError(
                f"原同步端口 {host}:{port} 已被占用，无法启动同步服务；"
                "请先释放该端口，或在界面改填其他空闲端口"
                "（填 0 可重新自动分配，变更端口后已配对手机需更新端口）。"
            ) from None
        if exc.errno == errno.EACCES or winerr == 10013:
            err_num = winerr or exc.errno
            raise RuntimeError(
                f"同步端口 {host}:{port} 受系统保留或权限限制无法绑定（Error {err_num}）；"
                "请改填其他端口或填 0 重新自动分配。"
            ) from None
        if exc.errno == errno.EADDRNOTAVAIL or winerr == 10049:
            raise RuntimeError(
                f"监听地址 {host} 当前不可用（可能网络已切换）；请核对当前本机 IPv4 地址。"
            ) from None
        raise RuntimeError(f"无法绑定同步地址 {host}:{port}（{exc}）。") from None
    finally:
        sock.close()


def _is_state_dir_locked(pairing_dir: Path) -> bool:
    """Return True if another process currently holds ``pairing_dir/server.lock``."""
    lock_path = pairing_dir / "server.lock"
    if not lock_path.exists():
        return False
    if lock_path.is_symlink():
        return True
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            with suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _terminate_is_hard_kill() -> bool:
    """True on Windows where Popen.terminate() invokes Win32 TerminateProcess (hard kill)."""
    return os.name == "nt"


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val) or val <= 0:
        return default
    return val


def _translate_start_failure(host: str, port: int, detail: str, log_path: Path) -> str:
    lower = detail.lower()
    if "address already in use" in lower or "10048" in lower or "eaddrinuse" in lower:
        return (
            f"原同步端口 {host}:{port} 已被占用，无法启动同步服务；"
            "请先释放该端口，或在界面改填其他空闲端口（填 0 可重新自动分配）。"
        )
    if "10013" in lower or "permission denied" in lower:
        return (
            f"同步端口 {host}:{port} 受系统保留或权限限制无法绑定；"
            "请改填其他端口或填 0 重新自动分配。"
        )
    if "10049" in lower or "cannot assign requested address" in lower:
        return f"监听地址 {host} 当前不可用，请核对当前本机 IPv4 地址。"
    if "state_dir_already_locked" in lower or "已有正在运行的同步服务" in detail:
        return "同一配对状态目录已有正在运行的同步服务实例，请勿重复启动。"
    return f"同步服务启动超时或异常退出，请查看日志：{log_path}"


def _read_receipt_source_devices(trip_db: Path, branch_id: str) -> list[str]:
    if not trip_db.is_file():
        return []
    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            rows = db.execute(
                "SELECT DISTINCT source_device_id FROM exchange_operation_receipts "
                "WHERE branch_id = ? AND kind = 'expense.create' "
                "  AND origin_direction = 'received' ORDER BY source_device_id",
                (branch_id,),
            ).fetchall()
            return [str(r[0]) for r in rows if r[0]]
    except sqlite3.Error:
        return []


def _read_trip_ledger_summary(trip_db: Path, branch_id: str) -> dict[str, Any] | None:
    if not trip_db.is_file():
        return None
    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            head = db.execute(
                "SELECT v.id, p.itinerary FROM versions v "
                "JOIN plans p ON p.version_id = v.id "
                "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                (branch_id,),
            ).fetchone()
            if head is None:
                return None
            expenses = (json.loads(head["itinerary"] or "{}")).get("expenses") or []
            paid_cents = sum(int(item.get("amount_cents", 0)) for item in expenses)
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            pending_outbound = 0
            confirmed_outbound = 0
            if "exchange_outbound_operations" in tables:
                rows = db.execute(
                    "SELECT delivery_state FROM exchange_outbound_operations WHERE branch_id = ?",
                    (branch_id,),
                ).fetchall()
                pending_outbound = sum(1 for r in rows if r["delivery_state"] != "confirmed")
                confirmed_outbound = sum(1 for r in rows if r["delivery_state"] == "confirmed")
            return {
                "head_revision_id": str(head["id"]),
                "expense_count": len(expenses),
                "paid_cents": paid_cents,
                "pending_outbound_count": pending_outbound,
                "confirmed_outbound_count": confirmed_outbound,
            }
    except (sqlite3.Error, ValueError, TypeError):
        return None


def _read_available_trips(trip_db: Path) -> list[dict[str, Any]]:
    """Read all non-archived trips and branches with head ledger/day summaries (read-only)."""
    if not trip_db.is_file():
        return []
    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            has_outbound = "exchange_outbound_operations" in tables
            sessions = db.execute(
                "SELECT id, title FROM sessions WHERE archived = 0 ORDER BY created_at, id"
            ).fetchall()
            trips: list[dict[str, Any]] = []
            for sess in sessions:
                travel_id = str(sess["id"])
                branch_rows = db.execute(
                    "SELECT id, title, is_primary FROM branches "
                    "WHERE session_id = ? ORDER BY is_primary DESC, created_at, id",
                    (travel_id,),
                ).fetchall()
                branches: list[dict[str, Any]] = []
                for br in branch_rows:
                    branch_id = str(br["id"])
                    head = db.execute(
                        "SELECT v.id, v.seq, p.itinerary FROM versions v "
                        "JOIN plans p ON p.version_id = v.id "
                        "WHERE v.branch_id = ? ORDER BY v.seq DESC LIMIT 1",
                        (branch_id,),
                    ).fetchone()
                    if head is None:
                        continue
                    itinerary_obj = json.loads(head["itinerary"] or "{}")
                    expenses = (
                        itinerary_obj.get("expenses") if isinstance(itinerary_obj, dict) else []
                    ) or []
                    days = (
                        itinerary_obj.get("days") if isinstance(itinerary_obj, dict) else []
                    ) or []
                    paid_cents = sum(int(item.get("amount_cents", 0)) for item in expenses)
                    pending_outbound = 0
                    confirmed_outbound = 0
                    if has_outbound:
                        ob_rows = db.execute(
                            "SELECT delivery_state FROM exchange_outbound_operations "
                            "WHERE branch_id = ?",
                            (branch_id,),
                        ).fetchall()
                        pending_outbound = sum(
                            1 for r in ob_rows if r["delivery_state"] != "confirmed"
                        )
                        confirmed_outbound = sum(
                            1 for r in ob_rows if r["delivery_state"] == "confirmed"
                        )
                    branches.append(
                        {
                            "branch_id": branch_id,
                            "title": str(br["title"]),
                            "is_primary": bool(br["is_primary"]),
                            "head_revision_id": str(head["id"]),
                            "revision_seq": int(head["seq"]),
                            "expense_count": len(expenses),
                            "paid_cents": paid_cents,
                            "day_count": len(days),
                            "pending_outbound_count": pending_outbound,
                            "confirmed_outbound_count": confirmed_outbound,
                        }
                    )
                if branches:
                    trips.append(
                        {
                            "travel_id": travel_id,
                            "title": str(sess["title"]),
                            "branches": branches,
                        }
                    )
            return trips
    except (sqlite3.Error, ValueError, TypeError):
        return []


def _find_trip_branch(
    available_trips: list[dict[str, Any]], travel_id: str | None, branch_id: str | None
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if not travel_id or not branch_id:
        return None
    for trip in available_trips:
        if trip["travel_id"] == travel_id:
            for branch in trip["branches"]:
                if branch["branch_id"] == branch_id:
                    return trip, branch
    return None


def _read_all_trip_branch_titles(
    trip_db: Path,
) -> tuple[dict[str, tuple[str, bool]], dict[tuple[str, str], str]]:
    """Read all session titles (+ archived flag) and branch titles (read-only) for diagnostics."""
    if not trip_db.is_file():
        return {}, {}
    try:
        with closing(
            sqlite3.connect(f"{trip_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        ) as db:
            db.row_factory = sqlite3.Row
            sessions = {
                str(r["id"]): (str(r["title"]), bool(r["archived"]))
                for r in db.execute("SELECT id, title, archived FROM sessions").fetchall()
            }
            branches = {
                (str(r["session_id"]), str(r["id"])): str(r["title"])
                for r in db.execute("SELECT id, session_id, title FROM branches").fetchall()
            }
            return sessions, branches
    except sqlite3.Error:
        return {}, {}


def _diagnose_unavailable_target(
    trip_db: Path,
    travel_id: str | None,
    branch_id: str | None,
) -> tuple[str, dict[str, Any]]:
    sessions, branches = _read_all_trip_branch_titles(trip_db)
    sess_info = sessions.get(travel_id) if travel_id else None
    branch_title = branches.get((travel_id, branch_id)) if (travel_id and branch_id) else None
    if sess_info is not None:
        sess_title, is_archived = sess_info
        if is_archived:
            return (
                f"已选中的旅行「{sess_title}」（{travel_id}）已归档，"
                "已停止生成替代目标的配对资料并拒绝缺少明确目标的授权请求；"
                "请重新选择可用旅行与分支。",
                {
                    "travel_id": travel_id,
                    "branch_id": branch_id,
                    "travel_title": sess_title,
                    "branch_title": branch_title,
                    "reason": "trip_archived",
                },
            )
        branch_label = (
            f"「{branch_title}」（{branch_id}）" if branch_title else f"（{branch_id or '—'}）"
        )
        return (
            f"已选中的分支{branch_label}在旅行「{sess_title}」中不可用，"
            "已停止生成替代目标的配对资料并拒绝缺少明确目标的授权请求；"
            "请重新选择可用旅行与分支。",
            {
                "travel_id": travel_id,
                "branch_id": branch_id,
                "travel_title": sess_title,
                "branch_title": branch_title,
                "reason": "branch_unavailable",
            },
        )
    return (
        f"已选中的旅行或分支（{travel_id or '—'} / {branch_id or '—'}）在当前隔离副本中不可用，"
        "已停止生成替代目标的配对资料并拒绝缺少明确目标的授权请求；"
        "请重新选择可用旅行与分支。",
        {
            "travel_id": travel_id,
            "branch_id": branch_id,
            "travel_title": None,
            "branch_title": branch_title,
            "reason": "target_missing",
        },
    )


def _resolve_target_state(
    trip_db: Path,
    available_trips: list[dict[str, Any]],
    cfg: dict[str, Any],
    ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve current target state without ever silently substituting an unavailable target."""
    sel_tid = cfg.get("selected_travel_id")
    sel_bid = cfg.get("selected_branch_id")
    if sel_tid or sel_bid:
        found = _find_trip_branch(available_trips, sel_tid, sel_bid)
        if found is not None:
            return {
                "status": "valid",
                "selected_target": found,
                "is_explicit": True,
                "error": None,
                "unavailable_target": None,
            }
        error_msg, details = _diagnose_unavailable_target(trip_db, sel_tid, sel_bid)
        return {
            "status": "unavailable",
            "selected_target": None,
            "is_explicit": True,
            "error": error_msg,
            "unavailable_target": details,
        }

    if ctx is None:
        return {
            "status": "uninitialized",
            "selected_target": None,
            "is_explicit": False,
            "error": None,
            "unavailable_target": None,
        }

    ctx_tid = str(ctx.get("travel_id") or "")
    ctx_bid = str(ctx.get("branch_id") or "")
    found = _find_trip_branch(available_trips, ctx_tid, ctx_bid)
    if found is not None:
        return {
            "status": "valid",
            "selected_target": found,
            "is_explicit": False,
            "error": None,
            "unavailable_target": None,
        }
    error_msg, details = _diagnose_unavailable_target(trip_db, ctx_tid, ctx_bid)
    return {
        "status": "unavailable",
        "selected_target": None,
        "is_explicit": False,
        "error": error_msg,
        "unavailable_target": details,
    }


class LanSyncManager:
    """Manage the isolated-trip foreground lan_pairing server from desktop.console."""

    def __init__(self, console_folder: Path, *, stop_timeout: float | None = None) -> None:
        self.root = prepare(console_folder / "lan-sync")
        self.trip_dir = self.root / "trip"
        self.trip_db = self.trip_dir / "travel.sqlite"
        self.context_path = self.root / "context.json"
        self.pairing_dir = self.root / "pairing-state"
        self.config_path = self.root / "sync-config.json"
        self.log_path = self.root / "sync.log"
        self.stop_timeout = (
            max(0.05, float(stop_timeout))
            if stop_timeout is not None
            else _parse_positive_float_env("TRAVELFLOW_LAN_STOP_TIMEOUT", 25.0)
        )
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._latest_pairing: dict[str, Any] | None = None
        self._source_preview: tuple[dict[str, Any], dict[str, Any]] | None = None

    def _load_config(self) -> dict[str, Any]:
        candidates = detect_bind_addresses()
        default_host = candidates[0] if (mode() == "windows-native" and candidates) else "127.0.0.1"
        default: dict[str, Any] = {
            "bind_host": default_host,
            "port": 0,
            "san_ips": [],
            "source_mode": "isolated",
            "source_database": None,
            "source_dataset_id": None,
            "selected_travel_id": None,
            "selected_branch_id": None,
            "enable_expense_create_v020": False,
        }
        if not self.config_path.is_file():
            return default
        try:
            saved = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return default
            sel_tid = saved.get("selected_travel_id")
            sel_bid = saved.get("selected_branch_id")
            raw_source_mode = saved.get("source_mode", "isolated")
            raw_source_db = saved.get("source_database")
            raw_source_ds = saved.get("source_dataset_id")
            if (
                raw_source_mode == "runtime_source"
                and isinstance(raw_source_db, str)
                and raw_source_db.strip()
            ):
                source_mode = "runtime_source"
                source_db: str | None = raw_source_db.strip()
                source_ds: str | None = (
                    raw_source_ds.strip()
                    if isinstance(raw_source_ds, str) and raw_source_ds.strip()
                    else None
                )
                enable_v020 = saved.get("enable_expense_create_v020") is True
            else:
                source_mode = "isolated"
                source_db = None
                source_ds = None
                enable_v020 = False
            return {
                "bind_host": _validate_ipv4(
                    saved.get("bind_host", default_host), field_name="监听地址"
                ),
                "port": _validate_port(saved.get("port", 0)),
                "san_ips": _parse_san_ips(saved.get("san_ips", [])),
                "source_mode": source_mode,
                "source_database": source_db,
                "source_dataset_id": source_ds,
                "selected_travel_id": (
                    sel_tid.strip() if isinstance(sel_tid, str) and sel_tid.strip() else None
                ),
                "selected_branch_id": (
                    sel_bid.strip() if isinstance(sel_bid, str) and sel_bid.strip() else None
                ),
                "enable_expense_create_v020": enable_v020,
            }
        except (OSError, ValueError, TypeError):
            return default

    def _save_config(self, cfg: dict[str, Any]) -> None:
        source_mode = cfg.get("source_mode") or "isolated"
        is_runtime = source_mode == "runtime_source" and bool(cfg.get("source_database"))
        write_json(
            self.config_path,
            {
                "bind_host": cfg["bind_host"],
                "port": cfg["port"],
                "san_ips": cfg["san_ips"],
                "source_mode": "runtime_source" if is_runtime else "isolated",
                "source_database": cfg.get("source_database") if is_runtime else None,
                "source_dataset_id": cfg.get("source_dataset_id") if is_runtime else None,
                "selected_travel_id": cfg.get("selected_travel_id"),
                "selected_branch_id": cfg.get("selected_branch_id"),
                "enable_expense_create_v020": bool(
                    is_runtime and cfg.get("enable_expense_create_v020") is True
                ),
            },
        )

    @staticmethod
    def _effective_v020_configured(cfg: dict[str, Any], active_src: dict[str, Any]) -> bool:
        """Return True iff v0.2.0-candidate.2 is explicitly enabled for this runtime source."""
        if (
            active_src.get("mode") != "runtime_source"
            or not active_src.get("ready")
            or not active_src.get("dataset_id")
            or cfg.get("enable_expense_create_v020") is not True
        ):
            return False
        saved_ds = cfg.get("source_dataset_id")
        return not (saved_ds and str(saved_ds) != str(active_src["dataset_id"]))

    def _resolve_active_source(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Resolve the currently configured sync source DB (isolated handoff or runtime source)."""
        if cfg.get("source_mode") == "runtime_source" and cfg.get("source_database"):
            db_path = Path(str(cfg["source_database"]))
            info = inspect_sync_database(db_path)
            raw_status = str(info.get("status") or "invalid")
            raw_kind = str(info.get("kind") or "")
            is_handoff = raw_kind == "handoff" or raw_status == "handoff"
            status = "handoff" if is_handoff else raw_status
            if not is_handoff and status == "enabled":
                resolved_db = Path(str(info["database"]))
                dataset_id = str(info["dataset_id"])
                return {
                    "mode": "runtime_source",
                    "db_path": resolved_db,
                    "ready": True,
                    "allow_source_sync": True,
                    "dataset_id": dataset_id,
                    "kind": str(info.get("kind") or "source"),
                    "status": "enabled",
                    "error": None,
                    "pre_enable_backup": info.get("pre_enable_backup"),
                    "context": {
                        "dataset_id": dataset_id,
                        "authorized_devices": [],
                    },
                }
            if is_handoff:
                err_msg = _translate_sync_db_error("cannot_enable_handoff_as_source")
            elif status == "owner_mismatch":
                err_msg = _translate_sync_db_error(
                    f"sync_owner_mismatch: {info.get('reason') or ''}"
                )
            elif status == "identity_mismatch":
                err_msg = _translate_sync_db_error("sync_identity_mismatch")
            elif status == "restored_copy":
                err_msg = _translate_sync_db_error("sync_restored_copy_not_enabled")
            elif status in ("unenabled", "enable_incomplete"):
                err_msg = _translate_sync_db_error("sync_not_enabled")
            else:
                err_msg = f"已配置的同步原库不可用或不存在：{db_path}"
            return {
                "mode": "runtime_source",
                "db_path": db_path,
                "ready": False,
                "allow_source_sync": True,
                "dataset_id": None,
                "kind": str(info.get("kind") or "invalid"),
                "status": status,
                "error": err_msg,
                "pre_enable_backup": info.get("pre_enable_backup"),
                "context": None,
            }

        ctx = self._load_context()
        ready = bool(self.trip_db.is_file() and ctx is not None)
        return {
            "mode": "isolated",
            "db_path": self.trip_db,
            "ready": ready,
            "allow_source_sync": False,
            "dataset_id": str(ctx["dataset_id"]) if (ready and ctx) else None,
            "kind": "handoff",
            "status": "handoff" if ready else "uninitialized",
            "error": None,
            "pre_enable_backup": None,
            "context": ctx if ready else None,
        }

    def _is_owned_proc_alive(self) -> bool:
        with self._lock:
            proc = self._proc
        return proc is not None and proc.poll() is None

    def _ensure_sync_service_stopped(self, action_label: str) -> None:
        """Fail closed unless old sync server is confirmed stopped (health, child proc, lock)."""
        live = self._control_call("GET", "/control/health")
        if live is not None and live[0] == 200 and live[1].get("ok"):
            raise ValueError(f"同步服务正在运行；请先停止同步服务，再{action_label}。")
        if self._is_owned_proc_alive() or _is_state_dir_locked(self.pairing_dir):
            raise ValueError(
                "无法确认旧同步服务已完全停止（同步状态目录锁仍被占用或进程尚未退出）；"
                f"已保留当前配置、授权和数据库状态，请先停止同步服务并在确认停服后重试{action_label}。"
            )

    def preview_source_sync(
        self,
        *,
        runtime: dict[str, Any] | None,
        runtime_unverified: bool = False,
        state_error: str | None = None,
        travel_id: Any,
        branch_id: Any,
        backup_dir: Any = "",
    ) -> dict[str, Any]:
        """Read-only preview of enabling sync for a trip/branch on the running normal-app DB."""
        if not isinstance(travel_id, str) or not 1 <= len(travel_id.strip()) <= 256:
            raise ValueError("请选择有效的目标旅行。")
        if not isinstance(branch_id, str) or not 1 <= len(branch_id.strip()) <= 256:
            raise ValueError("请选择有效的目标分支。")
        if backup_dir is not None and not isinstance(backup_dir, str):
            raise ValueError("备份目录地址必须是文本。")

        resolved_db, rt_err = _extract_runtime_application_db(
            runtime, runtime_unverified=runtime_unverified, state_error=state_error
        )
        if resolved_db is None:
            raise ValueError(rt_err or "无法从正在运行的旅行助手读取实际数据库。")

        db_info = inspect_sync_database(resolved_db)
        raw_status = str(db_info.get("status") or "invalid")
        raw_kind = str(db_info.get("kind") or "")
        if raw_kind == "handoff" or raw_status == "handoff":
            with self._lock:
                self._source_preview = None
            raise ValueError(_translate_sync_db_error("cannot_enable_handoff_as_source"))
        status = raw_status
        if status == "owner_mismatch":
            raise ValueError(
                _translate_sync_db_error(f"sync_owner_mismatch: {db_info.get('reason') or ''}")
            )
        if status == "identity_mismatch":
            raise ValueError(_translate_sync_db_error("sync_identity_mismatch"))
        if status not in ("unenabled", "enable_incomplete", "enabled", "restored_copy"):
            raise ValueError(_translate_sync_db_error("invalid_sync_database"))

        tid = travel_id.strip()
        bid = branch_id.strip()
        available_trips = _read_available_trips(resolved_db)
        found = _find_trip_branch(available_trips, tid, bid)
        if found is None:
            raise ValueError("所选旅行或分支在当前正在使用的数据库中不存在或已归档，请刷新后重选。")
        sel_trip, sel_branch = found

        raw_backup = (backup_dir or "").strip()
        explicit_backup_path: Path | None = None
        if raw_backup:
            explicit_backup_path = Path(os.path.abspath(os.path.expanduser(raw_backup)))
            if explicit_backup_path.is_symlink():
                raise ValueError("备份目录路径不能是符号链接。")

        existing_backup = db_info.get("pre_enable_backup")
        if (
            status == "enabled"
            and isinstance(existing_backup, dict)
            and existing_backup.get("path")
        ):
            backup_mode = "already_enabled"
            backup_location = str(existing_backup["path"])
        elif explicit_backup_path is not None:
            backup_mode = "explicit"
            backup_location = str(explicit_backup_path)
        else:
            backup_mode = "default_root"
            backup_location = str(pre_enable_backups_root(resolved_db))

        cfg = self._load_config()
        active_before = self._resolve_active_source(cfg)
        preview_dataset_id = db_info.get("dataset_id")
        same_path_source = cfg.get("source_mode") == "runtime_source" and _same_path(
            cfg.get("source_database"), resolved_db
        )
        same_dataset = bool(
            same_path_source
            and status == "enabled"
            and preview_dataset_id
            and (
                not cfg.get("source_dataset_id")
                or str(cfg.get("source_dataset_id")) == str(preview_dataset_id)
            )
        )
        will_switch_source = not same_dataset
        will_reset_v020_candidate = bool(
            will_switch_source and cfg.get("enable_expense_create_v020") is True
        )
        _, persisted_grants = _read_persisted_pairing_db(self.pairing_dir / "pairing.sqlite")
        other_source_grant_count = sum(
            1
            for g in persisted_grants
            if not preview_dataset_id or str(g.get("dataset_id") or "") != str(preview_dataset_id)
        )
        needs_restored_copy_confirm = status == "restored_copy" or (
            status == "enable_incomplete" and db_info.get("kind") == "restored_copy"
        )
        confirmation = secrets.token_hex(16)
        public_preview: dict[str, Any] = {
            "confirmation": confirmation,
            "database": str(resolved_db),
            "db_status": status,
            "db_kind": db_info.get("kind"),
            "dataset_id": preview_dataset_id,
            "copied_from_dataset_id": db_info.get("copied_from_dataset_id"),
            "travel_id": tid,
            "travel_title": str(sel_trip["title"]),
            "branch_id": bid,
            "branch_title": str(sel_branch["title"]),
            "head_revision_id": str(sel_branch["head_revision_id"]),
            "expense_count": int(sel_branch["expense_count"]),
            "paid_cents": int(sel_branch["paid_cents"]),
            "day_count": int(sel_branch["day_count"]),
            "backup_mode": backup_mode,
            "backup_location": backup_location,
            "explicit_backup_dir": str(explicit_backup_path) if explicit_backup_path else "",
            "existing_backup": existing_backup,
            "needs_restored_copy_confirm": needs_restored_copy_confirm,
            "will_switch_source": will_switch_source,
            "will_reset_v020_candidate": will_reset_v020_candidate,
            "previous_source_mode": active_before["mode"],
            "previous_source_database": str(active_before["db_path"]),
            "other_source_grant_count": other_source_grant_count,
        }
        internal_preview = {
            "database": resolved_db,
            "travel_id": tid,
            "branch_id": bid,
            "backup_dir": explicit_backup_path,
            "needs_restored_copy_confirm": needs_restored_copy_confirm,
        }
        with self._lock:
            self._source_preview = (public_preview, internal_preview)
        return public_preview

    def enable_runtime_source(
        self,
        *,
        runtime: dict[str, Any] | None,
        runtime_unverified: bool = False,
        state_error: str | None = None,
        confirmation: Any,
        allow_restored_copy: Any = False,
    ) -> dict[str, Any]:
        """Explicitly enable sync + verified D1 backup on the previewed running normal-app DB."""
        if type(allow_restored_copy) is not bool:
            raise ValueError("恢复副本确认参数必须是布尔值。")
        self._ensure_sync_service_stopped("启用或切换同步数据源")

        with self._lock:
            stored = self._source_preview
        if (
            stored is None
            or not isinstance(confirmation, str)
            or confirmation != stored[0]["confirmation"]
        ):
            raise ValueError("请先预览本次要启用的目标数据库、旅行分支与备份位置并确认。")

        public_preview, internal = stored
        resolved_db: Path = internal["database"]
        tid: str = internal["travel_id"]
        bid: str = internal["branch_id"]
        explicit_backup_dir: Path | None = internal["backup_dir"]

        current_rt_db, rt_err = _extract_runtime_application_db(
            runtime, runtime_unverified=runtime_unverified, state_error=state_error
        )
        if current_rt_db is None or not _same_path(current_rt_db, resolved_db):
            with self._lock:
                self._source_preview = None
            raise ValueError(
                rt_err or "正在运行的旅行助手数据库已发生变化，请重新预览后再确认启用同步。"
            )

        db_info = inspect_sync_database(resolved_db)
        if (
            str(db_info.get("kind") or "") == "handoff"
            or str(db_info.get("status") or "") == "handoff"
        ):
            with self._lock:
                self._source_preview = None
            raise ValueError(_translate_sync_db_error("cannot_enable_handoff_as_source"))

        if internal["needs_restored_copy_confirm"] and not allow_restored_copy:
            raise ValueError(
                _translate_sync_db_error("sync_restored_copy_requires_explicit_confirm")
            )

        available_trips = _read_available_trips(resolved_db)
        if _find_trip_branch(available_trips, tid, bid) is None:
            with self._lock:
                self._source_preview = None
            raise ValueError("预览选中的旅行或分支已不可用，请重新预览并选择有效目标。")

        try:
            enabled = enable_source_sync(
                resolved_db,
                allow_restored_copy=allow_restored_copy,
                backup_dir=explicit_backup_dir,
            )
        except (ValueError, OSError) as exc:
            # Keep self._source_preview so transient failures can be retried cleanly,
            # while never mutating sync-config.json on failure.
            raise ValueError(_translate_sync_db_error(str(exc))) from None

        cfg = self._load_config()
        new_dataset_id = str(enabled["dataset_id"])
        prev_dataset_id = cfg.get("source_dataset_id")
        same_source = (
            cfg.get("source_mode") == "runtime_source"
            and _same_path(cfg.get("source_database"), resolved_db)
            and (not prev_dataset_id or str(prev_dataset_id) == new_dataset_id)
        )
        cfg["source_mode"] = "runtime_source"
        cfg["source_database"] = str(resolved_db)
        cfg["source_dataset_id"] = new_dataset_id
        cfg["selected_travel_id"] = tid
        cfg["selected_branch_id"] = bid
        if not same_source:
            cfg["enable_expense_create_v020"] = False
        self._save_config(cfg)
        with self._lock:
            self._source_preview = None
            self._latest_pairing = None
        return {
            "database": str(resolved_db),
            "dataset_id": new_dataset_id,
            "kind": str(enabled["kind"]),
            "travel_id": tid,
            "travel_title": public_preview["travel_title"],
            "branch_id": bid,
            "branch_title": public_preview["branch_title"],
            "pre_enable_backup": enabled.get("pre_enable_backup"),
            "created": bool(enabled.get("created")),
            "reused": bool(enabled.get("reused")),
            "enable_expense_create_v020": bool(cfg["enable_expense_create_v020"]),
        }

    def switch_source_mode(self, *, source_mode: Any) -> dict[str, Any]:
        """Switch sync back to the isolated fictional trip entry without transferring grants."""
        if source_mode != "isolated":
            raise ValueError("仅支持切回隔离测试旅行入口；启用正常应用库请通过预览并确认流程。")
        self._ensure_sync_service_stopped("切换同步数据源")
        cfg = self._load_config()
        cfg["source_mode"] = "isolated"
        cfg["source_database"] = None
        cfg["source_dataset_id"] = None
        cfg["selected_travel_id"] = None
        cfg["selected_branch_id"] = None
        cfg["enable_expense_create_v020"] = False
        self._save_config(cfg)
        with self._lock:
            self._source_preview = None
            self._latest_pairing = None
        return {
            "source_mode": "isolated",
            "database": str(self.trip_db),
            "enable_expense_create_v020": False,
        }

    def set_expense_create_v020(self, *, enabled: Any) -> dict[str, Any]:
        """Explicitly toggle 0.2.0-candidate.2 ancestor-append on the active source DB."""
        if type(enabled) is not bool:
            raise ValueError("离线新增祖先追加候选开关参数必须是布尔值。")
        self._ensure_sync_service_stopped("开启或关闭离线新增祖先追加候选能力")
        cfg = self._load_config()
        active_src = self._resolve_active_source(cfg)
        if enabled:
            if cfg.get("source_mode") != "runtime_source":
                raise ValueError(
                    "仅支持在已显式启用的旅行助手原库数据源上开启离线新增祖先追加候选能力；"
                    "隔离测试旅行入口固定使用 0.1.0。"
                )
            if not active_src["ready"] or not active_src["dataset_id"]:
                raise ValueError(
                    active_src["error"]
                    or "当前配置的同步原库不可用，无法开启离线新增祖先追加候选能力。"
                )
            cfg["enable_expense_create_v020"] = True
            cfg["source_dataset_id"] = str(active_src["dataset_id"])
        else:
            cfg["enable_expense_create_v020"] = False
            if cfg.get("source_mode") == "runtime_source" and active_src.get("dataset_id"):
                cfg["source_dataset_id"] = str(active_src["dataset_id"])
        self._save_config(cfg)
        return {
            "enable_expense_create_v020": bool(cfg["enable_expense_create_v020"]),
            "source_mode": cfg["source_mode"],
            "source_database": cfg.get("source_database"),
            "version": EXPENSE_CREATE_V020_VERSION,
        }

    def _load_context(self) -> dict[str, Any] | None:
        if not self.context_path.is_file():
            return None
        try:
            data = json.loads(self.context_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _control_call(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 4.0
    ) -> tuple[int, dict[str, Any]] | None:
        control_file = self.pairing_dir / "control.json"
        if not control_file.is_file():
            return None
        try:
            info = json.loads(control_file.read_text(encoding="utf-8"))
            host = str(info["control_host"])
            port = int(info["control_port"])
            token = str(info["control_token"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if host != "127.0.0.1" or not 0 < port < 65536 or not token:
            return None

        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        headers = {"X-Control-Token": token}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(1024 * 1024)
            return resp.status, json.loads(raw.decode("utf-8"))
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            conn.close()

    def _require_live_control(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        reply = self._control_call(method, path, body)
        if reply is None:
            raise RuntimeError("同步服务未运行，请先启动同步服务。")
        code, data = reply
        if code != 200 or not data.get("ok"):
            raise ValueError(_translate_pairing_error(code, data))
        return data

    def _build_pairing_bundle(
        self,
        *,
        protocol: str,
        lan_host: str,
        lan_port: int,
        session: dict[str, Any],
        context: dict[str, Any] | None,
        selected_trip: dict[str, Any] | None = None,
        selected_branch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Strictly exclude control_port / control_token from phone-facing pairing data.
        bundle: dict[str, Any] = {
            "protocol": protocol,
            "lan_host": lan_host,
            "lan_port": int(lan_port),
            "cert_sha256": str(session["cert_sha256"]),
            "pairing_session_id": str(session["pairing_session_id"]),
            "pairing_code": str(session["pairing_code"]),
            "expires_at": str(session["expires_at"]),
            "pairing_session": {
                "pairing_session_id": str(session["pairing_session_id"]),
                "pairing_code": str(session["pairing_code"]),
                "cert_sha256": str(session["cert_sha256"]),
                "expires_at": str(session["expires_at"]),
            },
        }
        if context is not None and selected_trip is not None and selected_branch is not None:
            # Keep the exact 5-field trip payload readable by Android 1cb57ff (no unknown keys).
            bundle["trip"] = {
                "title": str(selected_trip["title"]),
                "dataset_id": str(context["dataset_id"]),
                "travel_id": str(selected_trip["travel_id"]),
                "branch_id": str(selected_branch["branch_id"]),
                "current_revision_id": str(selected_branch["head_revision_id"]),
            }
        return bundle

    def _ensure_isolated_trip(self, backend_py: Path) -> dict[str, Any]:
        existing = self._load_context()
        if self.trip_db.is_file() and existing is not None:
            return existing

        handoff_script = ROOT / "backend" / "scripts" / "exchange_trip_handoff.py"
        if self.trip_dir.exists() and not self.trip_db.is_file():
            raise RuntimeError(f"隔离测试旅行目录不完整，请手动清理后重试：{self.trip_dir}")
        proc = subprocess.run(
            [
                str(backend_py),
                str(handoff_script),
                "init-trip",
                "--work-dir",
                str(self.trip_dir),
                "--context-out",
                str(self.context_path),
            ],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=45.0,
            check=False,
        )
        if proc.returncode != 0:
            detail = (
                proc.stderr.decode("utf-8", errors="replace").strip()
                or proc.stdout.decode("utf-8", errors="replace").strip()
            )
            raise RuntimeError(f"初始化隔离测试旅行失败：{detail[:240]}")
        ctx = self._load_context()
        if ctx is None or not self.trip_db.is_file():
            raise RuntimeError("隔离测试旅行初始化完成但上下文文件缺失。")
        return ctx

    def start(
        self, *, bind_host: Any = None, port: Any = None, san_ips: Any = None
    ) -> dict[str, Any]:
        saved_cfg = self._load_config()
        raw_host = saved_cfg["bind_host"] if bind_host in (None, "") else bind_host
        raw_port = saved_cfg["port"] if port in (None, "") else port
        raw_sans = saved_cfg["san_ips"] if san_ips is None else san_ips

        host = _validate_ipv4(raw_host, field_name="监听地址")
        port_num = _validate_port(raw_port)
        extra_sans = _parse_san_ips(raw_sans)

        live = self._control_call("GET", "/control/health")
        if live is not None and live[0] == 200 and live[1].get("ok"):
            raise ValueError("同步服务已在运行；如需更改监听地址或端口，请先停止服务。")

        if port_num > 0:
            _check_bind_available(host, port_num)

        backend_py = sync_backend_python()
        if backend_py is None:
            raise RuntimeError(
                "未找到后端 Python 3.13+ 虚拟环境；请先点击「准备环境与构建」，"
                "或通过 TRAVELFLOW_SYNC_PYTHON 指定后端解释器。"
            )

        if saved_cfg["source_mode"] == "runtime_source":
            active_src = self._resolve_active_source(saved_cfg)
            if not active_src["ready"] or active_src["context"] is None:
                raise RuntimeError(
                    active_src["error"] or "已配置的原库同步数据源不可用，请核对或重新预览启用。"
                )
            active_db: Path = active_src["db_path"]
            try:
                validate_sync_database(active_db, allow_source=True)
            except ValueError as exc:
                raise RuntimeError(_translate_sync_db_error(str(exc))) from None
            ctx: dict[str, Any] = active_src["context"]
            allow_source_sync = True
            enable_v020 = self._effective_v020_configured(saved_cfg, active_src)
            active_dataset_id: str | None = str(active_src["dataset_id"])
        else:
            ctx = self._ensure_isolated_trip(backend_py)
            active_db = self.trip_db
            allow_source_sync = False
            enable_v020 = False
            active_dataset_id = None

        available_trips = _read_available_trips(active_db)
        target_state = _resolve_target_state(active_db, available_trips, saved_cfg, ctx)
        can_open_pairing = target_state["status"] == "valid"

        prepare(self.pairing_dir)
        cmd = [
            str(backend_py),
            "-m",
            "desktop.lan_pairing",
            "serve",
            "--state-dir",
            str(self.pairing_dir),
            "--bind",
            host,
            "--port",
            str(port_num),
            "--trip-db",
            str(active_db),
        ]
        if allow_source_sync:
            cmd.append("--allow-source-sync")
        if enable_v020:
            cmd.append("--enable-expense-create-v020")
        if can_open_pairing:
            cmd.append("--open-pairing")
        for ip in extra_sans:
            cmd.extend(["--san-ip", ip])

        log_offset = self.log_path.stat().st_size if self.log_path.is_file() else 0
        with open(self.log_path, "ab") as log_handle:
            proc = subprocess.Popen(
                cmd,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log_handle,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

        assert proc.stdout is not None
        first_line: list[bytes] = []

        def _read_first() -> None:
            first_line.append(proc.stdout.readline())  # type: ignore[union-attr]

        reader = threading.Thread(target=_read_first, daemon=True)
        reader.start()
        reader.join(timeout=30.0)
        if reader.is_alive() or not first_line or not first_line[0]:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            with suppress(OSError):
                proc.stdout.close()
            detail = ""
            if self.log_path.is_file():
                try:
                    with open(self.log_path, "rb") as fh:
                        fh.seek(log_offset)
                        detail = fh.read(8192).decode("utf-8", errors="replace")
                except OSError:
                    detail = ""
            raise RuntimeError(_translate_start_failure(host, port_num, detail, self.log_path))

        try:
            info = json.loads(first_line[0].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            if proc.poll() is None:
                proc.terminate()
            with suppress(OSError):
                proc.stdout.close()
            raise RuntimeError("同步服务返回了无法解析的启动信息。") from exc

        def _drain_stdout() -> None:
            assert proc.stdout is not None
            try:
                with open(self.log_path, "ab") as sink:
                    for chunk in iter(lambda: proc.stdout.read(4096), b""):
                        sink.write(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    proc.stdout.close()

        threading.Thread(target=_drain_stdout, daemon=True).start()

        # Persist the ACTUAL bound port (preserving any selected target) for reuse on restart.
        actual_port = int(info["lan_port"])
        new_cfg = {
            **saved_cfg,
            "bind_host": host,
            "port": actual_port,
            "san_ips": extra_sans,
            "source_dataset_id": active_dataset_id,
            "enable_expense_create_v020": enable_v020,
        }
        self._save_config(new_cfg)
        available_trips = _read_available_trips(active_db)
        target_state = _resolve_target_state(active_db, available_trips, new_cfg, ctx)
        resolved_target = target_state["selected_target"]
        sel_trip, sel_branch = resolved_target if resolved_target is not None else (None, None)
        session = info.get("pairing_session")
        bundle = (
            self._build_pairing_bundle(
                protocol=str(info.get("protocol", "travelflow-lan-pairing/0-draft")),
                lan_host=str(info["lan_host"]),
                lan_port=actual_port,
                session=session,
                context=ctx,
                selected_trip=sel_trip,
                selected_branch=sel_branch,
            )
            if target_state["status"] == "valid" and isinstance(session, dict)
            else None
        )
        with self._lock:
            self._proc = proc
            self._latest_pairing = bundle
        return {
            "lan_host": str(info["lan_host"]),
            "lan_port": actual_port,
            "expense_create_v020_enabled": bool(info.get("expense_create_v020_enabled")),
        }

    def stop(self, *, timeout: float | None = None) -> None:
        wait_seconds = self.stop_timeout if timeout is None else max(0.05, float(timeout))
        incomplete_msg = (
            "同步服务停服尚未完成：原服务进程仍在清理未完成事务并持有状态目录锁，"
            "已保留原进程，请稍后重试停止。"
        )
        with self._lock:
            proc = self._proc
            self._latest_pairing = None
        reply = self._control_call("POST", "/control/stop", {})
        deadline = time.monotonic() + wait_seconds
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.05, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                # On Windows, Popen.terminate() is Win32 TerminateProcess (hard kill), which
                # would abort in-flight cleanup; and when /control/stop was already accepted,
                # the server is actively draining/rolling back. Keep the process alive for retry.
                if _terminate_is_hard_kill() or reply is not None:
                    raise RuntimeError(incomplete_msg) from None
                # On POSIX when control plane did not reply, send graceful SIGTERM (never SIGKILL).
                proc.terminate()
                try:
                    proc.wait(timeout=min(5.0, max(0.5, wait_seconds)))
                except subprocess.TimeoutExpired:
                    raise RuntimeError(incomplete_msg) from None
        elif reply is not None or _is_state_dir_locked(self.pairing_dir):
            while time.monotonic() < deadline:
                if self._control_call(
                    "GET", "/control/health", timeout=1.0
                ) is None and not _is_state_dir_locked(self.pairing_dir):
                    break
                time.sleep(0.05)
        while time.monotonic() < deadline and _is_state_dir_locked(self.pairing_dir):
            time.sleep(0.05)
        if _is_state_dir_locked(self.pairing_dir):
            raise RuntimeError(incomplete_msg)
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def open_pairing(self, *, ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS) -> dict[str, Any]:
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 600:
            raise ValueError("配对有效期需在 30 至 600 秒之间。")
        cfg = self._load_config()
        active_src = self._resolve_active_source(cfg)
        active_db: Path = active_src["db_path"]
        ctx = active_src["context"]
        available_trips = _read_available_trips(active_db) if active_src["ready"] else []
        target_state = _resolve_target_state(active_db, available_trips, cfg, ctx)
        if target_state["status"] != "valid" or target_state["selected_target"] is None:
            with self._lock:
                self._latest_pairing = None
            raise ValueError(
                target_state["error"]
                or active_src["error"]
                or "当前未选中可用旅行与分支，已停止生成配对资料；请先重新选择。"
            )
        sel_trip, sel_branch = target_state["selected_target"]
        data = self._require_live_control(
            "POST", "/control/pairing/open", {"ttl_seconds": ttl_seconds}
        )
        session = data.get("pairing_session") or {
            "pairing_session_id": data["pairing_session_id"],
            "pairing_code": data["pairing_code"],
            "cert_sha256": data["cert_sha256"],
            "expires_at": data["expires_at"],
        }
        bundle = self._build_pairing_bundle(
            protocol=str(data.get("protocol", "travelflow-lan-pairing/0-draft")),
            lan_host=str(data["lan_host"]),
            lan_port=int(data["lan_port"]),
            session=session,
            context=ctx,
            selected_trip=sel_trip,
            selected_branch=sel_branch,
        )
        with self._lock:
            self._latest_pairing = bundle
        return bundle

    def select_target(self, *, travel_id: Any, branch_id: Any) -> dict[str, Any]:
        """Select the target trip & branch for future pairing/grants without touching old grants."""
        if not isinstance(travel_id, str) or not 1 <= len(travel_id.strip()) <= 256:
            raise ValueError("请选择有效的目标旅行。")
        if not isinstance(branch_id, str) or not 1 <= len(branch_id.strip()) <= 256:
            raise ValueError("请选择有效的目标分支。")
        tid = travel_id.strip()
        bid = branch_id.strip()
        cfg = self._load_config()
        active_src = self._resolve_active_source(cfg)
        active_db: Path = active_src["db_path"]
        available_trips = _read_available_trips(active_db) if active_db.is_file() else []
        found = _find_trip_branch(available_trips, tid, bid)
        if found is None:
            source_label = (
                "当前同步原库" if active_src["mode"] == "runtime_source" else "当前隔离副本"
            )
            raise ValueError(f"所选旅行或分支不存在于{source_label}中，请刷新后重新选择。")
        sel_trip, sel_branch = found
        cfg["selected_travel_id"] = tid
        cfg["selected_branch_id"] = bid
        self._save_config(cfg)
        # Invalidate any stale pairing bundle built for a previous trip/branch.
        with self._lock:
            bundle = self._latest_pairing
            if (
                isinstance(bundle, dict)
                and isinstance(bundle.get("trip"), dict)
                and (
                    bundle["trip"].get("travel_id") != tid or bundle["trip"].get("branch_id") != bid
                )
            ):
                self._latest_pairing = None
        return {
            "travel_id": tid,
            "travel_title": str(sel_trip["title"]),
            "branch_id": bid,
            "branch_title": str(sel_branch["title"]),
            "head_revision_id": str(sel_branch["head_revision_id"]),
        }

    def approve(self, *, request_id: Any, sas_code: Any) -> dict[str, Any]:
        if not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 128:
            raise ValueError("缺少有效的配对请求标识。")
        if (
            not isinstance(sas_code, str)
            or len(sas_code.strip()) != 6
            or not sas_code.strip().isdigit()
        ):
            raise ValueError("核对短码必须是 6 位数字。")
        return self._require_live_control(
            "POST",
            "/control/pairing/approve",
            {"request_id": request_id.strip(), "sas_code": sas_code.strip()},
        )

    def reject(self, *, request_id: Any) -> dict[str, Any]:
        if not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 128:
            raise ValueError("缺少有效的配对请求标识。")
        return self._require_live_control(
            "POST", "/control/pairing/reject", {"request_id": request_id.strip()}
        )

    def authorize_trip(
        self,
        *,
        device_id: Any,
        source_device_id: Any,
        travel_id: Any = None,
        branch_id: Any = None,
        can_read_expense_snapshot: Any = False,
        can_read_itinerary_snapshot: Any = False,
    ) -> dict[str, Any]:
        if not isinstance(device_id, str) or not 1 <= len(device_id.strip()) <= 128:
            raise ValueError("缺少有效的已配对设备标识。")
        if not isinstance(source_device_id, str) or not 1 <= len(source_device_id.strip()) <= 256:
            raise ValueError("请填写业务设备标识（source_device_id）。")
        if type(can_read_expense_snapshot) is not bool:
            raise ValueError("整分支快照读取授权参数必须是布尔值。")
        if type(can_read_itinerary_snapshot) is not bool:
            raise ValueError("按天行程快照读取授权参数必须是布尔值。")
        cfg = self._load_config()
        active_src = self._resolve_active_source(cfg)
        ctx = active_src["context"]
        active_db: Path = active_src["db_path"]
        if not active_src["ready"] or ctx is None:
            raise RuntimeError(
                active_src["error"] or "尚未初始化同步数据源，请先启用或启动同步服务。"
            )
        available_trips = _read_available_trips(active_db)
        if travel_id is not None or branch_id is not None:
            if (
                not isinstance(travel_id, str)
                or not 1 <= len(travel_id.strip()) <= 256
                or not isinstance(branch_id, str)
                or not 1 <= len(branch_id.strip()) <= 256
            ):
                raise ValueError("目标旅行或分支标识无效。")
            found = _find_trip_branch(available_trips, travel_id.strip(), branch_id.strip())
            if found is None:
                raise ValueError("所选目标旅行或分支不存在或已不可用，无法授权；请重新选择。")
            target_travel_id = travel_id.strip()
            target_branch_id = branch_id.strip()
        else:
            target_state = _resolve_target_state(active_db, available_trips, cfg, ctx)
            if target_state["status"] != "valid" or target_state["selected_target"] is None:
                raise ValueError(
                    target_state["error"]
                    or "当前未选中可用旅行与分支，已拒绝缺少明确目标的授权请求；请先重新选择。"
                )
            sel_trip, sel_branch = target_state["selected_target"]
            target_travel_id = str(sel_trip["travel_id"])
            target_branch_id = str(sel_branch["branch_id"])
        return self._require_live_control(
            "POST",
            "/control/devices/bind-exchange",
            {
                "device_id": device_id.strip(),
                "dataset_id": str(ctx["dataset_id"]),
                "source_device_id": source_device_id.strip(),
                "travel_id": target_travel_id,
                "branch_id": target_branch_id,
                "can_write": True,
                "can_lookup_receipt": True,
                "can_read_expense_snapshot": can_read_expense_snapshot,
                "can_read_itinerary_snapshot": can_read_itinerary_snapshot,
            },
        )

    def set_snapshot_permission(
        self, *, device_id: Any, can_read_expense_snapshot: Any
    ) -> dict[str, Any]:
        if not isinstance(device_id, str) or not 1 <= len(device_id.strip()) <= 128:
            raise ValueError("缺少有效的设备标识。")
        if type(can_read_expense_snapshot) is not bool:
            raise ValueError("整分支快照读取授权参数必须是布尔值。")
        return self._require_live_control(
            "POST",
            "/control/devices/snapshot-permission",
            {
                "device_id": device_id.strip(),
                "can_read_expense_snapshot": can_read_expense_snapshot,
            },
        )

    def set_itinerary_snapshot_permission(
        self, *, device_id: Any, can_read_itinerary_snapshot: Any
    ) -> dict[str, Any]:
        if not isinstance(device_id, str) or not 1 <= len(device_id.strip()) <= 128:
            raise ValueError("缺少有效的设备标识。")
        if type(can_read_itinerary_snapshot) is not bool:
            raise ValueError("按天行程快照读取授权参数必须是布尔值。")
        return self._require_live_control(
            "POST",
            "/control/devices/itinerary-snapshot-permission",
            {
                "device_id": device_id.strip(),
                "can_read_itinerary_snapshot": can_read_itinerary_snapshot,
            },
        )

    def revoke(self, *, device_id: Any) -> dict[str, Any]:
        if not isinstance(device_id, str) or not 1 <= len(device_id.strip()) <= 128:
            raise ValueError("缺少有效的设备标识。")
        return self._require_live_control(
            "POST", "/control/devices/revoke", {"device_id": device_id.strip()}
        )

    def snapshot(
        self,
        runtime: dict[str, Any] | None = None,
        *,
        runtime_unverified: bool = False,
        state_error: str | None = None,
    ) -> dict[str, Any]:
        # Only invalidate the pairing observed before polling the service and storage.
        with self._lock:
            observed_pairing = self._latest_pairing
            stored_preview = self._source_preview
        cfg = self._load_config()
        active_src = self._resolve_active_source(cfg)
        active_db: Path = active_src["db_path"]
        ctx = active_src["context"]
        active_dataset_id: str | None = active_src["dataset_id"]

        runtime_source = inspect_runtime_source(
            runtime,
            runtime_unverified=runtime_unverified,
            state_error=state_error,
            active_source_mode=cfg["source_mode"],
            active_source_database=cfg.get("source_database"),
        )
        source_preview: dict[str, Any] | None = None
        if stored_preview is not None:
            if (
                runtime_source["available"]
                and runtime_source["can_enable"]
                and _same_path(runtime_source["database"], stored_preview[0]["database"])
            ):
                source_preview = stored_preview[0]
            else:
                with self._lock:
                    if self._source_preview is stored_preview:
                        self._source_preview = None

        candidates = detect_bind_addresses()
        backend_py = sync_backend_python()
        # Liveness uses O(1) /control/health so large outbound/grant history can never cause
        # truncation or false "stopped" detection.
        health_reply = self._control_call("GET", "/control/health", timeout=2.0)
        is_live = (
            health_reply is not None and health_reply[0] == 200 and bool(health_reply[1].get("ok"))
        )
        live_reply = self._control_call("GET", "/control/status", timeout=2.0) if is_live else None
        status_ok = (
            live_reply is not None and live_reply[0] == 200 and bool(live_reply[1].get("ok"))
        )

        available_trips = _read_available_trips(active_db) if active_src["ready"] else []
        target_state = _resolve_target_state(active_db, available_trips, cfg, ctx)
        target_unavailable = target_state["status"] == "unavailable"
        resolved_target = target_state["selected_target"]
        all_sessions, all_branches = (
            _read_all_trip_branch_titles(active_db) if active_src["ready"] else ({}, {})
        )

        def _enrich_grants(raw_grants: list[dict[str, Any]]) -> list[dict[str, Any]]:
            enriched: list[dict[str, Any]] = []
            for g in raw_grants:
                tid = str(g.get("travel_id") or "")
                bid = str(g.get("branch_id") or "")
                g_ds = str(g.get("dataset_id") or "")
                other_dataset = bool(active_dataset_id and g_ds and g_ds != active_dataset_id)
                if other_dataset:
                    travel_title = tid
                    branch_title = bid
                else:
                    sess_meta = all_sessions.get(tid)
                    if sess_meta is not None:
                        travel_title = f"{sess_meta[0]}（已归档）" if sess_meta[1] else sess_meta[0]
                    else:
                        travel_title = tid
                    branch_title = all_branches.get((tid, bid), bid)
                enriched.append(
                    {
                        **g,
                        "travel_title": travel_title,
                        "branch_title": branch_title,
                        "other_dataset": other_dataset,
                    }
                )
            return enriched

        pairing_db = self.pairing_dir / "pairing.sqlite"
        if status_ok:
            assert live_reply is not None
            live_status: dict[str, Any] | None = live_reply[1]
            devices = list(live_status.get("devices") or [])
            raw_grants = list(live_status.get("exchange_grants") or [])
        else:
            live_status = None
            devices, raw_grants = _read_persisted_pairing_db(pairing_db)
        raw_grant_history = _read_persisted_grant_history(pairing_db)

        outbound_corrections: dict[str, Any] = {
            "summary": empty_outbound_summary(),
            "items": [],
            "items_total": 0,
            "items_truncated": False,
        }
        trip_info: dict[str, Any] | None = None
        if active_src["ready"] and ctx is not None and resolved_target is not None:
            sel_trip, sel_branch = resolved_target
            sel_tid = str(sel_trip["travel_id"])
            sel_bid = str(sel_branch["branch_id"])
            outbound_corrections = classify_outbound_corrections(
                active_db,
                devices=devices,
                exchange_grants=raw_grants,
                grant_history=raw_grant_history,
                branch_id=sel_bid,
                travel_id=sel_tid,
                dataset_id=str(ctx["dataset_id"]),
                max_items=40,
            )
            ob_summary = outbound_corrections["summary"]
            trip_info = {
                "title": str(sel_trip["title"]),
                "branch_title": str(sel_branch["title"]),
                "dataset_id": str(ctx["dataset_id"]),
                "travel_id": sel_tid,
                "branch_id": sel_bid,
                "fork_branch_id": str(ctx.get("fork_branch_id") or ""),
                "database": str(active_db),
                "head_revision_id": str(sel_branch["head_revision_id"]),
                "expense_count": sel_branch["expense_count"],
                "paid_cents": sel_branch["paid_cents"],
                "day_count": sel_branch["day_count"],
                "pending_outbound_count": sel_branch["pending_outbound_count"],
                "confirmed_outbound_count": sel_branch["confirmed_outbound_count"],
                "deliverable_outbound_count": ob_summary["deliverable"],
                "revoked_outbound_count": ob_summary["undeliverable_revoked"],
                "ungranted_outbound_count": ob_summary["undeliverable_ungranted"],
                "unknown_origin_outbound_count": ob_summary["unknown_origin"],
                "pre_enable_backup": active_src["pre_enable_backup"],
                "default_source_devices": [
                    str(item) for item in (ctx.get("authorized_devices") or []) if item
                ],
                "receipt_source_devices": _read_receipt_source_devices(active_db, sel_bid),
            }
        elif active_src["ready"] and ctx is not None and active_db.is_file():
            outbound_corrections = classify_outbound_corrections(
                active_db,
                devices=devices,
                exchange_grants=raw_grants,
                grant_history=raw_grant_history,
                dataset_id=str(ctx["dataset_id"]),
                max_items=40,
            )

        enriched_grants = _enrich_grants(raw_grants)
        # Keep snapshot grant history bounded (latest entry per paired_device+dataset+source,
        # capped at 50) while full raw_grant_history above drives exact classification.
        dedup_hist: dict[tuple[str, str, str], dict[str, Any]] = {}
        for h in raw_grant_history:
            key = (
                str(h.get("paired_device_id") or ""),
                str(h.get("dataset_id") or ""),
                str(h.get("source_device_id") or ""),
            )
            dedup_hist[key] = h
        bounded_hist = list(dedup_hist.values())[-50:]
        enriched_grant_history = _enrich_grants(bounded_hist)

        v020_supported = bool(active_src["mode"] == "runtime_source" and active_src["ready"])
        v020_configured = self._effective_v020_configured(cfg, active_src)
        effective_cfg = {**cfg, "enable_expense_create_v020": v020_configured}
        common_source_fields = {
            "source_mode": active_src["mode"],
            "source_database": str(active_db),
            "source_db_status": active_src["status"],
            "source_db_kind": active_src["kind"],
            "source_db_error": active_src["error"],
            "pre_enable_backup": active_src["pre_enable_backup"],
            "runtime_source": runtime_source,
            "source_preview": source_preview,
            "isolated_trip_exists": bool(
                self.trip_db.is_file() and self._load_context() is not None
            ),
            "trip_db": str(active_db),
            "trip_db_exists": bool(active_src["ready"]),
            "trip": trip_info,
            "expense_create_v020_supported": v020_supported,
            "expense_create_v020_configured": v020_configured,
            "expense_create_v020_version": EXPENSE_CREATE_V020_VERSION,
        }

        if is_live:
            assert health_reply is not None
            health = health_reply[1]
            lan_host = str(
                (live_status.get("lan_host") if live_status else None)
                or health.get("lan_host")
                or cfg["bind_host"]
            )
            lan_port = int(
                (live_status.get("lan_port") if live_status else None)
                or health.get("lan_port")
                or 0
            )
            cert_sha = str(
                (live_status.get("cert_sha256") if live_status else None)
                or health.get("cert_sha256")
                or ""
            )
            exchange_enabled = bool(
                live_status.get("exchange_enabled")
                if live_status is not None
                else health.get("exchange_enabled")
            )
            live_v020_enabled = bool(
                live_status.get("expense_create_v020_enabled")
                if (live_status is not None and "expense_create_v020_enabled" in live_status)
                else health.get("expense_create_v020_enabled", False)
            )
            with self._lock:
                bundle = observed_pairing if self._latest_pairing is observed_pairing else None
                if bundle is not None:
                    expired = False
                    try:
                        exp_dt = datetime.fromisoformat(str(bundle["expires_at"]))
                        expired = datetime.now(UTC) >= exp_dt
                    except ValueError:
                        expired = True
                    target_mismatch = (
                        trip_info is not None
                        and isinstance(bundle.get("trip"), dict)
                        and (
                            bundle["trip"].get("dataset_id") != trip_info["dataset_id"]
                            or bundle["trip"].get("travel_id") != trip_info["travel_id"]
                            or bundle["trip"].get("branch_id") != trip_info["branch_id"]
                        )
                    )
                    if (
                        target_unavailable
                        or trip_info is None
                        or expired
                        or target_mismatch
                        or bundle.get("cert_sha256") != cert_sha
                        or int(bundle.get("lan_port") or 0) != lan_port
                    ):
                        self._latest_pairing = None
                        bundle = None
                    elif isinstance(bundle.get("trip"), dict):
                        # Preserve exact 5-field trip payload readable by Android 1cb57ff.
                        bundle = {
                            **bundle,
                            "trip": {
                                "title": str(trip_info["title"]),
                                "dataset_id": str(trip_info["dataset_id"]),
                                "travel_id": str(trip_info["travel_id"]),
                                "branch_id": str(trip_info["branch_id"]),
                                "current_revision_id": str(trip_info["head_revision_id"]),
                            },
                        }
            return {
                "running": True,
                "service_lock_held": True,
                "service_stop_unverified": False,
                "windows_native": mode() == "windows-native",
                "backend_python_ready": backend_py is not None,
                "state_dir": str(self.pairing_dir),
                "bind_candidates": candidates,
                "config": effective_cfg,
                "lan_host": lan_host,
                "lan_port": lan_port,
                "cert_sha256": cert_sha,
                "exchange_enabled": exchange_enabled,
                "expense_create_v020_enabled": live_v020_enabled,
                "pairing": bundle,
                "pairing_json": json.dumps(bundle, ensure_ascii=False, indent=2)
                if bundle
                else None,
                "pending_requests": list((live_status or {}).get("pending_requests") or []),
                "devices": devices,
                "exchange_grants": enriched_grants,
                "exchange_grant_history": enriched_grant_history,
                "observed_source_devices": dict(
                    (live_status or {}).get("observed_source_devices") or {}
                ),
                "outbound_corrections": outbound_corrections,
                "available_trips": available_trips,
                "target_unavailable": target_unavailable,
                "target_error": target_state["error"],
                "unavailable_target": target_state["unavailable_target"],
                **common_source_fields,
            }

        with self._lock:
            if self._latest_pairing is observed_pairing:
                self._latest_pairing = None
        lock_held = self._is_owned_proc_alive() or _is_state_dir_locked(self.pairing_dir)
        return {
            "running": False,
            "service_lock_held": lock_held,
            "service_stop_unverified": lock_held,
            "windows_native": mode() == "windows-native",
            "backend_python_ready": backend_py is not None,
            "state_dir": str(self.pairing_dir),
            "bind_candidates": candidates,
            "config": effective_cfg,
            "lan_host": None,
            "lan_port": None,
            "cert_sha256": _read_cert_sha256(self.pairing_dir / "server.crt"),
            "exchange_enabled": False,
            "expense_create_v020_enabled": False,
            "pairing": None,
            "pairing_json": None,
            "pending_requests": [],
            "devices": devices,
            "exchange_grants": enriched_grants,
            "exchange_grant_history": enriched_grant_history,
            "observed_source_devices": {},
            "outbound_corrections": outbound_corrections,
            "available_trips": available_trips,
            "target_unavailable": target_unavailable,
            "target_error": target_state["error"],
            "unavailable_target": target_state["unavailable_target"],
            **common_source_fields,
        }
