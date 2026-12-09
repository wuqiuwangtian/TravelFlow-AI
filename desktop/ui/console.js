"use strict";
const byId = (id) => document.getElementById(id);
let token = location.hash.slice(1);
try {
  if (token) sessionStorage.setItem("travelflow-console", token);
  else token = sessionStorage.getItem("travelflow-console") || "";
} catch { /* The current launch token still works if storage is unavailable. */ }
history.replaceState(null, "", "/");
let state = null;
let dirty = false;
let loaded = false;
let submitting = false;
let ended = false;
let refreshing = false;
let connected = false;
let lastConfirmation = null;
let lastRecovery = null;
let pendingPick = null;
let lastBackup = null;
let lastSyncConfigSig = null;
let syncDirty = false;
let lastPendingSig = null;
let lastDevicesSig = null;
let lastOutboxSig = null;
let lastTripsSig = null;
let lastRuntimeTripsSig = null;
let syncTargetDraft = null;
let syncEnableDraft = null;
let syncSourcePreviewDirty = false;
let lastSyncSourceConfirmation = null;
const syncSourceDrafts = new Map();
const syncSnapshotDrafts = new Map();
const syncItineraryDrafts = new Map();
const labels = { backup: "正在备份并校验数据库…", restore: "正在校验并恢复副本…", recover: "正在核对实例归属与运行锁…", pick: "正在等待系统文件选择器…", inspect: "正在核对配置和数据…", prepare: "正在准备环境与构建，请等待完成…", start: "正在启动旅行助手…", stop: "正在安全停止旅行助手…", exit: "正在停止并退出管理器…", "sync-start": "正在启动手机同步服务…", "sync-stop": "正在停止同步服务…", "sync-open-pairing": "正在生成新的配对资料…", "sync-select-target": "正在切换目标旅行与分支（不转移已有授权）…", "sync-preview-source": "正在预览运行中旅行助手数据库、目标与备份位置…", "sync-enable-source": "正在创建并校验启用前 D1 备份并启用原库同步…", "sync-switch-source": "正在切换同步数据源（不转移已有授权）…", "sync-v020-candidate": "正在更新离线新增祖先追加候选开关…", "sync-approve": "正在批准配对请求…", "sync-reject": "正在拒绝配对请求…", "sync-authorize": "正在授权该设备访问选中的旅行与分支…", "sync-snapshot-permission": "正在更新整分支只读消费快照权限…", "sync-itinerary-snapshot-permission": "正在更新按天只读行程快照权限…", "sync-revoke": "正在撤销设备并移除旅行授权…" };
const modes = { "windows-native": "Windows 原生", wsl: "WSL Linux", linux: "Linux" };
async function api(path, payload) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch(path, { signal: controller.signal, cache: "no-store", headers: { "X-TravelFlow-Control": token, "Content-Type": "application/json" }, ...(payload ? { method: "POST", body: JSON.stringify(payload) } : {}) });
    if (!response.ok) {
      if (response.status === 403) throw new Error("管理入口已失效，请重新打开启动入口。");
      const body = await response.json(); throw new Error(body.error || "管理请求失败，请重试。");
    }
    return await response.json();
  } catch (error) {
    if (error.name === "AbortError") throw new Error("管理请求超时；操作可能已被接收，请等待状态核对后再决定是否重试。");
    throw error;
  } finally { clearTimeout(timer); }
}
function payload() { const qa = byId("profile").value === "application-qa"; return { profile: byId("profile").value, env_file: qa ? "" : byId("env-file").value.trim(), database: byId("database").value.trim(), ports: [Number(byId("backend-port").value), Number(byId("frontend-port").value)] }; }
function showError(message) { byId("error").hidden = !message; byId("error").textContent = message || ""; }
function formatYuan(cents) {
  return typeof cents === "number" ? (cents / 100).toFixed(2) + " 元（" + cents + " 分）" : "—";
}
function sameDbPath(a, b) {
  if (!a || !b) return false;
  const norm = (p) =>
    state?.mode === "windows-native"
      ? String(p).replace(/\//g, "\\").toLowerCase()
      : String(p);
  return norm(a) === norm(b);
}
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function renderSync(busy) {
  const sync = state?.sync;
  if (!sync) return;
  if (!syncDirty && sync.config) {
    const cfgSig = JSON.stringify(sync.config);
    if (cfgSig !== lastSyncConfigSig) {
      byId("sync-bind-host").value = sync.config.bind_host || "127.0.0.1";
      byId("sync-port").value = String(sync.config.port ?? 0);
      byId("sync-san-ips").value = (sync.config.san_ips || []).join(", ");
      lastSyncConfigSig = cfgSig;
    }
  }
  const canDom = typeof document.createElement === "function";
  if (canDom && Array.isArray(sync.bind_candidates)) {
    const list = byId("sync-bind-list");
    if (list && list.dataset?.candidates !== sync.bind_candidates.join(",")) {
      list.textContent = "";
      for (const ip of sync.bind_candidates) {
        const opt = document.createElement("option");
        opt.value = ip;
        list.appendChild(opt);
      }
      if (list.dataset) list.dataset.candidates = sync.bind_candidates.join(",");
    }
  }
  const sourceMode = sync.source_mode || "isolated";
  const isRuntimeSource = sourceMode === "runtime_source";
  const sourceDbError = sync.source_db_error || "";
  const sourceDbBroken = isRuntimeSource && sync.source_db_status !== "enabled";
  byId("sync-env-hint").textContent = sync.windows_native
    ? "当前为 Windows 原生环境，支持从正在运行的旅行助手原库启用同步或使用隔离测试旅行；配对设备 ID 与业务来源 ID 相互独立，切换数据源不会自动转移旧授权。"
    : "当前处于非 Windows 原生环境，支持从正在运行的旅行助手原库启用同步或使用隔离测试旅行；物理手机局域网直连请使用 Windows 原生环境。";
  const targetUnavailable = Boolean(sync.target_unavailable);
  const targetError = sync.target_error || "";
  const stopUnverified = Boolean(!sync.running && (sync.service_stop_unverified || sync.service_lock_held));
  const serviceActiveOrLocked = Boolean(sync.running || stopUnverified);
  byId("sync-fields").disabled = busy || serviceActiveOrLocked;
  byId("sync-start").disabled = busy || serviceActiveOrLocked || !sync.backend_python_ready || sourceDbBroken;
  byId("sync-stop").disabled = busy || (!sync.running && !stopUnverified);
  byId("sync-open-pairing").disabled = busy || !sync.running || targetUnavailable || sourceDbBroken;
  const savedPort = Number(sync.config?.port || 0);
  byId("sync-state").textContent = !connected
    ? "管理连接未确认，同步服务状态暂不可操作；请等待重新核对。"
    : !sync.backend_python_ready
      ? "未找到后端 Python 3.13+ 虚拟环境，请先准备环境与构建或配置 TRAVELFLOW_SYNC_PYTHON。"
      : sync.running
        ? `同步服务运行中（https://${sync.lan_host}:${sync.lan_port}）`
        : stopUnverified
          ? "无法确认旧同步服务已完全停止（同步状态目录锁仍被占用或健康检查无响应）；已保留当前配置、授权和数据库状态，请点击「停止同步服务」确认停服后重试。"
          : savedPort > 0
            ? `同步服务已停止（重启将沿用已保存端口 ${savedPort} 与同一证书）`
            : "同步服务已停止（首次启动将自动分配并保存端口）";
  byId("sync-endpoint").textContent = sync.running
    ? `https://${sync.lan_host}:${sync.lan_port}`
    : savedPort > 0
      ? `未监听（上次固定：https://${sync.config.bind_host}:${savedPort}）`
      : "未监听";
  byId("sync-cert").textContent = sync.cert_sha256 || "尚未生成（首次启动时创建）";
  const sourceModeEl = byId("sync-source-mode");
  if (sourceModeEl) {
    sourceModeEl.textContent = isRuntimeSource
      ? (sourceDbBroken ? "旅行助手原库（当前不可用，请核对）" : "旅行助手原库（已显式启用同步）")
      : "隔离测试旅行（北京三日游）";
  }
  const trip = sync.trip;
  const syncDb = trip?.database || (sync.trip_db_exists ? sync.trip_db : (isRuntimeSource ? (sync.source_database || "") : ""));
  const syncDbEl = byId("sync-db");
  if (syncDbEl) {
    syncDbEl.textContent = syncDb || "尚未初始化（首次启动同步服务时创建）";
  }
  const backupPathEl = byId("sync-backup-path");
  if (backupPathEl) {
    const preBackup = sync.pre_enable_backup || trip?.pre_enable_backup || null;
    if (preBackup?.path) {
      const shaShort = preBackup.sha256 ? `（已校验 SHA-256：${String(preBackup.sha256).slice(0, 12)}…）` : "";
      backupPathEl.textContent = `${preBackup.path}${shaShort}`;
    } else if (isRuntimeSource) {
      backupPathEl.textContent = "未检测到启用前备份记录";
    } else {
      backupPathEl.textContent = "隔离测试旅行入口无需原库启用前备份";
    }
  }
  const availableTrips = Array.isArray(sync.available_trips) ? sync.available_trips : [];
  byId("sync-trip").textContent = sourceDbBroken
    ? (sourceDbError || "当前配置的同步原库不可用，请核对或切回隔离入口。")
    : targetUnavailable
      ? (targetError || "当前已选中的旅行已归档或分支不可用，请重新选择可用旅行与分支。")
      : trip
        ? `${trip.title}（${trip.branch_title || trip.branch_id}） · 旅行 ${trip.travel_id} · 分支 ${trip.branch_id} · 数据集 ${trip.dataset_id}`
        : isRuntimeSource
          ? "已配置原库，请选择可用旅行与分支"
          : "首次启动时自动初始化隔离测试旅行（北京三日游）";
  const outbox = sync.outbound_corrections || null;
  const outboxSummary = outbox?.summary || null;
  const outboxItems = Array.isArray(outbox?.items) ? outbox.items : [];
  if (targetUnavailable) {
    byId("sync-ledger").textContent = "当前选中目标不可用，请先重新选择可用旅行与分支";
  } else if (trip && trip.expense_count !== null) {
    let queueText;
    if (typeof trip.deliverable_outbound_count === "number" || outboxSummary) {
      const deliverable = typeof trip.deliverable_outbound_count === "number"
        ? trip.deliverable_outbound_count
        : Number(outboxSummary?.deliverable || 0);
      const revoked = typeof trip.revoked_outbound_count === "number"
        ? trip.revoked_outbound_count
        : Number(outboxSummary?.undeliverable_revoked || 0);
      const ungranted = typeof trip.ungranted_outbound_count === "number"
        ? trip.ungranted_outbound_count
        : Number(outboxSummary?.undeliverable_ungranted || 0);
      const unknown = typeof trip.unknown_origin_outbound_count === "number"
        ? trip.unknown_origin_outbound_count
        : Number(outboxSummary?.unknown_origin || 0);
      const parts = [
        `授权有效可发 ${deliverable}`,
        `已撤权无法投递 ${revoked}`,
      ];
      if (ungranted > 0) parts.push(`未授权暂不可发 ${ungranted}`);
      if (unknown > 0) parts.push(`归属不明 ${unknown}`);
      parts.push(`已确认 ${trip.confirmed_outbound_count}`);
      queueText = parts.join(" / ");
    } else {
      queueText = `待发更正 ${trip.pending_outbound_count} / 已确认 ${trip.confirmed_outbound_count}`;
    }
    byId("sync-ledger").textContent =
      `${trip.expense_count} 笔消费 · 共 ${formatYuan(trip.paid_cents)} · 分支头 ${trip.head_revision_id} · ${queueText}`;
  } else {
    byId("sync-ledger").textContent = "尚未初始化";
  }

  const v020Version = sync.expense_create_v020_version || "0.2.0-candidate.2";
  const v020Supported = Boolean(
    sync.expense_create_v020_supported !== undefined
      ? sync.expense_create_v020_supported
      : (isRuntimeSource && !sourceDbBroken && sync.trip_db_exists)
  );
  const v020Configured = Boolean(
    sync.expense_create_v020_configured !== undefined
      ? sync.expense_create_v020_configured
      : (v020Supported && sync.config?.enable_expense_create_v020 === true)
  );
  const v020Live = Boolean(sync.running && sync.expense_create_v020_enabled === true);
  const v020Mismatch = Boolean(sync.running && v020Live !== v020Configured);
  const v020StatusEl = byId("sync-v020-status");
  if (v020StatusEl) {
    if (!isRuntimeSource) {
      v020StatusEl.textContent = "未启用（隔离测试旅行固定使用 0.1.0）";
    } else if (sourceDbBroken) {
      v020StatusEl.textContent = "未启用（当前原库不可用）";
    } else if (sync.running) {
      if (v020Mismatch) {
        v020StatusEl.textContent = v020Live
          ? `运行中已生效（${v020Version}，与已保存配置不同，重启后按配置关闭）`
          : "运行中未生效（0.1.0，与已保存配置不同，重启后按配置开启）";
      } else {
        v020StatusEl.textContent = v020Live
          ? `运行中已生效（${v020Version}）`
          : "运行中未生效（默认 0.1.0）";
      }
    } else {
      v020StatusEl.textContent = v020Configured
        ? `已开启（${v020Version}，待启动同步服务生效）`
        : "已关闭（默认 0.1.0）";
    }
  }
  const v020CfgEl = byId("sync-v020-configured");
  if (v020CfgEl) {
    if (!isRuntimeSource) {
      v020CfgEl.textContent = "已关闭（仅支持已显式启用的原库数据源）";
    } else if (sourceDbBroken) {
      v020CfgEl.textContent = "已关闭（当前原库不可用）";
    } else {
      v020CfgEl.textContent = v020Configured
        ? `已开启（${v020Version}）`
        : "已关闭（默认 0.1.0）";
    }
  }
  const v020LiveEl = byId("sync-v020-live");
  if (v020LiveEl) {
    if (!connected) {
      v020LiveEl.textContent = "管理连接未确认，请等待重新核对";
    } else if (sync.running) {
      v020LiveEl.textContent = v020Live
        ? `服务实报：已生效（${v020Version}）`
        : "服务实报：未生效（使用 0.1.0）";
    } else if (stopUnverified) {
      v020LiveEl.textContent = "无法确认旧同步服务已完全停止，暂不能核对或调整开关";
    } else {
      v020LiveEl.textContent = "同步服务未启动（下次启动将按上方配置生效）";
    }
  }
  const v020HintEl = byId("sync-v020-hint");
  if (v020HintEl) {
    if (!isRuntimeSource) {
      v020HintEl.textContent =
        "隔离测试旅行固定使用 0.1.0；如需开启离线新增祖先追加候选，请先从下方启用并切换至旅行助手原库数据源。切换数据源不会沿用上一个来源的启用状态。";
    } else if (sourceDbBroken) {
      v020HintEl.textContent = "当前配置的原库不可用，暂不能开启候选能力；请先核对原库状态。";
    } else if (sync.running) {
      v020HintEl.textContent = v020Mismatch
        ? "提示：当前运行中的同步服务实际生效状态与已保存配置不同；请先停止并重新启动同步服务，再核对服务实际生效状态。"
        : "同步服务正在运行；如需开启或关闭候选能力，请先点击上方「停止同步服务」，调整后再重启并核对服务实际生效状态。关闭后手机端沿用 0.1.0 回执查询恢复历史入账。";
    } else if (stopUnverified) {
      v020HintEl.textContent =
        "无法确认旧同步服务已完全停止（同步状态目录锁仍被占用）；请先点击「停止同步服务」确认停服后再调整候选开关。";
    } else if (v020Configured) {
      v020HintEl.textContent =
        "已为当前原库开启离线新增祖先追加候选（不改变已有设备授权与快照权限）；启动同步服务后可核对实际生效状态。切换数据源或切回隔离入口时会自动关闭。";
    } else {
      v020HintEl.textContent =
        "旧配置默认关闭（0.1.0）；可在当前原库显式开启离线新增祖先追加候选，关闭后手机端沿用 0.1.0 回执查询核实历史操作。";
    }
  }
  const v020EnableBtn = byId("sync-v020-enable");
  const v020DisableBtn = byId("sync-v020-disable");
  const canToggleV020 = connected && !busy && !serviceActiveOrLocked && v020Supported
    && Boolean(sync.source_dataset_id);
  if (v020EnableBtn) {
    v020EnableBtn.hidden = v020Configured;
    v020EnableBtn.disabled = !canToggleV020;
  }
  if (v020DisableBtn) {
    v020DisableBtn.hidden = !v020Configured;
    v020DisableBtn.disabled = !canToggleV020;
  }

  const useTripDbBtn = byId("sync-use-trip-db");
  const openTripLink = byId("sync-open-trip");
  const appNoticeEl = byId("sync-app-notice");
  const runtime = state?.runtime || null;
  const backendSvc = runtime?.services?.find((service) => service.role === "backend");
  const frontendSvc = runtime?.services?.find((service) => service.role === "frontend");
  const actualDb = backendSvc?.database || "";
  const sameDbRunning = Boolean(runtime && actualDb && syncDb && sameDbPath(actualDb, syncDb));
  const otherDbRunning = Boolean(runtime && syncDb && (!actualDb || !sameDbPath(actualDb, syncDb)));
  const tripUrl =
    connected && sameDbRunning && runtime?.ready && !state.runtime_unverified && !state.state_error && frontendSvc && trip && !targetUnavailable
      ? `http://127.0.0.1:${frontendSvc.port}/chat/${encodeURIComponent(trip.travel_id)}?branch=${encodeURIComponent(trip.branch_id)}`
      : "";
  if (openTripLink) {
    openTripLink.hidden = !tripUrl;
    if (tripUrl) {
      openTripLink.href = tripUrl;
      openTripLink.textContent = `在旅行页面打开「${trip.title} / ${trip.branch_title || trip.branch_id}」`;
    } else {
      openTripLink.href = "#";
      openTripLink.textContent = "在旅行页面打开当前隔离旅行与分支";
    }
  }
  if (useTripDbBtn) {
    useTripDbBtn.hidden = isRuntimeSource || !syncDb || sameDbRunning;
    useTripDbBtn.disabled =
      busy ||
      isRuntimeSource ||
      !syncDb ||
      sameDbRunning ||
      otherDbRunning ||
      Boolean(state?.runtime_unverified) ||
      Boolean(state?.state_error) ||
      targetUnavailable;
  }
  if (appNoticeEl) {
    if (!syncDb) {
      appNoticeEl.hidden = true;
      appNoticeEl.textContent = "";
    } else if (otherDbRunning) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "sync-warn";
      appNoticeEl.textContent = isRuntimeSource
        ? `已有运行中的旅行助手实例正在打开其他数据库（${actualDb || "未知路径"}），与当前已配置的同步原库（${syncDb}）不同；已保留原实例，请核对后再打开或切换数据源。`
        : `已有运行中的旅行助手实例正在打开其他数据库（${actualDb || "未知路径"}），与当前隔离同步库（${syncDb}）不同；已保留原实例，请先点击上方「停止旅行助手」，再填入隔离同步库并预览启动。`;
    } else if (state?.runtime_unverified || state?.state_error) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "sync-warn";
      appNoticeEl.textContent =
        "当前存在未确认的运行实例状态；已保留现场，请先核对并恢复运行状态后再打开同步库。";
    } else if (sameDbRunning && targetUnavailable) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "sync-warn";
      appNoticeEl.textContent =
        "旅行助手已打开同步库，但当前选中的旅行或分支不可用；请先在下方重新选择可用目标。";
    } else if (sameDbRunning && !runtime?.ready) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "sync-warn";
      appNoticeEl.textContent =
        "旅行助手正在打开此同步库但健康检查尚未通过；请等待就绪或停止后重试。";
    } else if (sameDbRunning && trip) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "hint";
      appNoticeEl.textContent = isRuntimeSource
        ? "旅行助手已打开同一同步原库，点击上方按钮可直接进入所选旅行与分支查看手机新增消费并更正金额。"
        : "旅行助手已打开同一隔离同步数据库，点击上方按钮可直接进入所选旅行与分支查看手机新增消费并更正金额。";
    } else if (isRuntimeSource) {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "hint";
      appNoticeEl.textContent =
        `同步服务当前指向原库（${syncDb}）；如需在网页中查看或编辑，请从上方「真实应用」打开此数据库。`;
    } else {
      appNoticeEl.hidden = false;
      appNoticeEl.className = "hint";
      appNoticeEl.textContent =
        "点击「在隔离体验中填入并预览此库」将复用隔离体验（application-qa）启动入口打开此虚构隔离库，不会读取个人数据库或 .env。";
    }
  }

  const targetErrEl = byId("sync-target-error");
  if (targetErrEl) {
    const errText = sourceDbBroken
      ? (sourceDbError || "已配置的同步原库不可用，请核对或切回隔离入口。")
      : targetUnavailable
        ? (targetError || "当前已选中的旅行已归档或分支不可用，请重新选择可用旅行与分支。")
        : "";
    targetErrEl.hidden = !errText;
    targetErrEl.textContent = errText;
  }

  // Running normal-application source selection, preview, and explicit enablement panel.
  const rtSrc = sync.runtime_source || null;
  const rtHintEl = byId("sync-runtime-source-hint");
  const rtFormEl = byId("sync-runtime-source-form");
  const rtFallbackActions = byId("sync-source-fallback-actions");
  const switchBtn = byId("sync-switch-isolated");
  const switchAltBtn = byId("sync-switch-isolated-alt");
  const gotoIsolatedBtn = byId("sync-goto-isolated-entry");
  const rtAvailable = Boolean(rtSrc?.available);
  const rtIsHandoff = Boolean(
    rtAvailable && (rtSrc?.is_handoff || rtSrc?.kind === "handoff" || rtSrc?.status === "handoff")
  );
  const rtTrips = Array.isArray(rtSrc?.trips) ? rtSrc.trips : [];
  if (rtHintEl) {
    if (!rtSrc) {
      rtHintEl.textContent = "启动真实应用（application）并运行就绪后，可从旅行助手实际打开的数据库选择旅行与分支，预览目标与备份位置并确认启用。";
    } else if (!rtAvailable) {
      rtHintEl.textContent = rtSrc.reason || "尚未检测到正在运行的真实应用实例。";
    } else if (rtIsHandoff) {
      rtHintEl.textContent = `当前旅行助手打开的是隔离测试旅行库（${rtSrc.database || ""}），无需在此按原库启用同步；请直接使用或切回已有的隔离测试旅行同步入口。`;
    } else if (rtSrc.reason) {
      rtHintEl.textContent = rtSrc.reason;
    } else if (rtSrc.matches_active_sync_source) {
      rtHintEl.textContent = "当前同步服务已指向正在运行的旅行助手原库；可重新选择旅行/分支或停服后切回隔离测试旅行。";
    } else {
      rtHintEl.textContent = "已从正在运行的旅行助手读取到实际数据库；请先选择旅行与分支，预览目标与启用前 D1 备份位置，确认后再启用同步。";
    }
  }
  const showRtForm = Boolean(rtAvailable && !rtIsHandoff && rtSrc?.can_enable && rtTrips.length > 0);
  if (rtFormEl) rtFormEl.hidden = !showRtForm;
  if (switchBtn) {
    switchBtn.hidden = !isRuntimeSource;
    switchBtn.disabled = busy || serviceActiveOrLocked;
  }
  const showSwitchAlt = !showRtForm && isRuntimeSource;
  const showGotoIsolated = !showRtForm && !isRuntimeSource && rtIsHandoff;
  if (rtFallbackActions) rtFallbackActions.hidden = !(showSwitchAlt || showGotoIsolated);
  if (switchAltBtn) {
    switchAltBtn.hidden = !showSwitchAlt;
    switchAltBtn.disabled = busy || serviceActiveOrLocked;
  }
  if (gotoIsolatedBtn) {
    gotoIsolatedBtn.hidden = !showGotoIsolated;
    gotoIsolatedBtn.disabled = busy;
  }

  const dbStatusLabels = {
    unenabled: "未启用同步（启用前将自动创建并校验 D1 备份）",
    enable_incomplete: "上次启用未完成（可安全重试并核对备份）",
    enabled: "已启用同步（沿用既有数据集身份与启用前备份）",
    restored_copy: "D1 恢复副本（需明确确认分配全新数据集身份）",
    handoff: "隔离测试旅行库",
    owner_mismatch: "归属不符（跨运行方式或非真实应用库）",
    identity_mismatch: "身份文件缺失或不匹配（已拒绝访问）",
  };
  if (showRtForm) {
    const rtDbEl = byId("sync-runtime-db");
    const rtStEl = byId("sync-runtime-db-status");
    if (rtDbEl) rtDbEl.textContent = rtSrc.database || "—";
    if (rtStEl) rtStEl.textContent = dbStatusLabels[rtSrc.status] || rtSrc.status || "—";
    const enTripSel = byId("sync-enable-trip-select");
    const enBranchSel = byId("sync-enable-branch-select");
    const enBackupInput = byId("sync-enable-backup-dir");
    const prevBtn = byId("sync-preview-source");
    if (canDom && enTripSel && enBranchSel) {
      const rtTripsSig = JSON.stringify({
        database: rtSrc.database,
        trips: rtTrips.map((t) => ({
          id: t.travel_id,
          title: t.title,
          branches: (t.branches || []).map((b) => ({
            id: b.branch_id,
            title: b.title,
            primary: b.is_primary,
            expenses: b.expense_count,
          })),
        })),
      });
      if (rtTripsSig !== lastRuntimeTripsSig) {
        lastRuntimeTripsSig = rtTripsSig;
        const wantTid =
          (syncEnableDraft?.database === rtSrc.database ? syncEnableDraft.travel_id : null) ||
          (rtSrc.matches_active_sync_source ? trip?.travel_id : null) ||
          rtTrips[0].travel_id;
        enTripSel.textContent = "";
        for (const item of rtTrips) {
          const opt = document.createElement("option");
          opt.value = item.travel_id;
          opt.textContent = `${item.title}（${item.travel_id}）`;
          enTripSel.appendChild(opt);
        }
        const validTid = rtTrips.some((t) => t.travel_id === wantTid) ? wantTid : rtTrips[0].travel_id;
        enTripSel.value = validTid;
        const chosen = rtTrips.find((t) => t.travel_id === validTid) || rtTrips[0];
        const wantBid =
          (syncEnableDraft?.database === rtSrc.database ? syncEnableDraft.branch_id : null) ||
          (rtSrc.matches_active_sync_source ? trip?.branch_id : null) ||
          chosen?.branches?.[0]?.branch_id ||
          "";
        enBranchSel.textContent = "";
        for (const br of chosen?.branches || []) {
          const opt = document.createElement("option");
          opt.value = br.branch_id;
          const primaryTag = br.is_primary ? "主分支" : "备选分支";
          opt.textContent = `${br.title}（${primaryTag} · ${br.branch_id} · ${br.expense_count}笔）`;
          enBranchSel.appendChild(opt);
        }
        const validBid = (chosen?.branches || []).some((b) => b.branch_id === wantBid)
          ? wantBid
          : (chosen?.branches?.[0]?.branch_id || "");
        enBranchSel.value = validBid;
      }
      enTripSel.disabled = busy;
      enBranchSel.disabled = busy;
    }
    if (enBackupInput) {
      enBackupInput.disabled = busy || rtSrc.status === "enabled";
      if (rtSrc.status === "enabled" && rtSrc.pre_enable_backup?.path) {
        enBackupInput.placeholder = `已存在启用前备份：${rtSrc.pre_enable_backup.path}`;
      } else if (rtSrc.default_backup_root) {
        enBackupInput.placeholder = `留空自动创建于 ${rtSrc.default_backup_root}`;
      }
    }
    if (prevBtn) prevBtn.disabled = busy || !connected;
  }

  const srcPreview = !syncSourcePreviewDirty && connected && !rtIsHandoff ? (sync.source_preview || null) : null;
  const srcPreviewBox = byId("sync-source-preview-box");
  if (srcPreview?.confirmation !== lastSyncSourceConfirmation) {
    lastSyncSourceConfirmation = srcPreview?.confirmation || null;
    if (byId("sync-enable-confirm")) byId("sync-enable-confirm").checked = false;
    if (byId("sync-enable-restored-copy")) byId("sync-enable-restored-copy").checked = false;
  }
  if (srcPreviewBox) {
    srcPreviewBox.hidden = !srcPreview;
    if (srcPreview) {
      if (byId("sync-prev-db")) byId("sync-prev-db").textContent = srcPreview.database;
      if (byId("sync-prev-target")) {
        byId("sync-prev-target").textContent =
          `${srcPreview.travel_title} / ${srcPreview.branch_title}（旅行 ${srcPreview.travel_id} · 分支 ${srcPreview.branch_id} · ${srcPreview.expense_count} 笔消费 · ${formatYuan(srcPreview.paid_cents)}）`;
      }
      if (byId("sync-prev-backup")) {
        const modeNote =
          srcPreview.backup_mode === "already_enabled"
            ? "（已校验的启用前备份，沿用原包）"
            : srcPreview.backup_mode === "explicit"
              ? "（将在此新目录创建并校验 D1 备份）"
              : "（将在此同级目录下自动创建并校验 D1 备份包；若存在内容一致的重试备份则复用）";
        byId("sync-prev-backup").textContent = `${srcPreview.backup_location} ${modeNote}`;
      }
      if (byId("sync-prev-status")) {
        byId("sync-prev-status").textContent =
          dbStatusLabels[srcPreview.db_status] || srcPreview.db_status;
      }
      const warnEl = byId("sync-prev-switch-warn");
      if (warnEl) {
        const warnParts = [];
        if (srcPreview.will_switch_source) {
          warnParts.push("确认后将把同步数据源切换至此数据库；切换数据源不会自动转移其他数据源的旧授权。");
        }
        if (srcPreview.will_reset_v020_candidate) {
          warnParts.push("切换数据源后，离线新增祖先追加候选开关将自动重置为关闭，不会沿用上一个来源的启用状态。");
        }
        if (srcPreview.other_source_grant_count > 0) {
          warnParts.push(`当前已有 ${srcPreview.other_source_grant_count} 台设备授权在其他数据源，不会自动转移。`);
        }
        if (sync.running) {
          warnParts.push("同步服务当前正在运行，请先点击上方「停止同步服务」后再确认启用。");
        } else if (stopUnverified) {
          warnParts.push("无法确认旧同步服务已完全停止（同步状态目录锁仍被占用），请先点击上方「停止同步服务」确认停服后再重试确认启用。");
        }
        warnEl.hidden = warnParts.length === 0;
        warnEl.textContent = warnParts.join(" ");
      }
      const restoredRow = byId("sync-enable-restored-row");
      const restoredChk = byId("sync-enable-restored-copy");
      const confirmChk = byId("sync-enable-confirm");
      const submitBtn = byId("sync-enable-submit");
      if (restoredRow) restoredRow.hidden = !srcPreview.needs_restored_copy_confirm;
      if (confirmChk) confirmChk.disabled = busy;
      if (restoredChk) restoredChk.disabled = busy;
      if (submitBtn) {
        submitBtn.disabled =
          busy ||
          serviceActiveOrLocked ||
          !confirmChk?.checked ||
          (Boolean(srcPreview.needs_restored_copy_confirm) && !restoredChk?.checked);
      }
    }
  }

  const targetBox = byId("sync-target-box");
  if (targetBox) {
    targetBox.hidden = availableTrips.length === 0;
  }
  if (canDom && availableTrips.length > 0) {
    const tripSel = byId("sync-trip-select");
    const branchSel = byId("sync-branch-select");
    const applyBtn = byId("sync-apply-target");
    const tripsSig = JSON.stringify({
      availableTrips: availableTrips.map((t) => ({
        id: t.travel_id,
        title: t.title,
        branches: (t.branches || []).map((b) => ({
          id: b.branch_id,
          title: b.title,
          primary: b.is_primary,
          expenses: b.expense_count,
          days: b.day_count,
        })),
      })),
      selectedTrip: trip?.travel_id || null,
      selectedBranch: trip?.branch_id || null,
    });
    const populateBranches = (selectedTid, preferredBid) => {
      if (!branchSel) return;
      const chosenTrip = availableTrips.find((t) => t.travel_id === selectedTid) || availableTrips[0];
      branchSel.textContent = "";
      for (const br of chosenTrip?.branches || []) {
        const opt = document.createElement("option");
        opt.value = br.branch_id;
        const primaryTag = br.is_primary ? "主分支" : "备选分支";
        opt.textContent = `${br.title}（${primaryTag} · ${br.branch_id} · ${br.expense_count}笔/${br.day_count}天）`;
        branchSel.appendChild(opt);
      }
      const validBid = (chosenTrip?.branches || []).some((b) => b.branch_id === preferredBid)
        ? preferredBid
        : (chosenTrip?.branches?.[0]?.branch_id || "");
      branchSel.value = validBid;
    };
    if (tripsSig !== lastTripsSig && tripSel && branchSel) {
      lastTripsSig = tripsSig;
      const desiredTid = syncTargetDraft?.travel_id || trip?.travel_id || availableTrips[0].travel_id;
      const desiredBid = syncTargetDraft?.branch_id || trip?.branch_id || "";
      tripSel.textContent = "";
      for (const item of availableTrips) {
        const opt = document.createElement("option");
        opt.value = item.travel_id;
        opt.textContent = `${item.title}（${item.travel_id}）`;
        tripSel.appendChild(opt);
      }
      const validTid = availableTrips.some((t) => t.travel_id === desiredTid)
        ? desiredTid
        : availableTrips[0].travel_id;
      tripSel.value = validTid;
      populateBranches(validTid, desiredBid);
    }
    if (tripSel) tripSel.disabled = busy;
    if (branchSel) branchSel.disabled = busy;
    if (applyBtn && tripSel && branchSel) {
      const changed =
        Boolean(tripSel.value) &&
        Boolean(branchSel.value) &&
        (tripSel.value !== trip?.travel_id || branchSel.value !== trip?.branch_id);
      applyBtn.disabled = busy || !changed;
    }
  }

  const showPairing = connected && Boolean(sync.running) && Boolean(sync.pairing) && !targetUnavailable;
  byId("sync-pairing-box").hidden = !showPairing;
  if (showPairing) {
    const pairTrip = sync.pairing.trip;
    const pairTargetEl = byId("sync-pair-target");
    if (pairTargetEl) {
      let pairBranchTitle = pairTrip?.branch_title || "";
      if (!pairBranchTitle && pairTrip) {
        if (trip && trip.travel_id === pairTrip.travel_id && trip.branch_id === pairTrip.branch_id) {
          pairBranchTitle = trip.branch_title || "";
        } else {
          const matchedTrip = availableTrips.find((t) => t.travel_id === pairTrip.travel_id);
          const matchedBr = matchedTrip?.branches?.find((b) => b.branch_id === pairTrip.branch_id);
          pairBranchTitle = matchedBr?.title || "";
        }
      }
      pairTargetEl.textContent = pairTrip
        ? `${pairTrip.title} / ${pairBranchTitle || pairTrip.branch_id}（旅行 ${pairTrip.travel_id} · 分支 ${pairTrip.branch_id}）`
        : "—";
    }
    byId("sync-pair-endpoint").textContent = `https://${sync.pairing.lan_host}:${sync.pairing.lan_port}`;
    byId("sync-pair-code").textContent = sync.pairing.pairing_code;
    byId("sync-pair-session").textContent = sync.pairing.pairing_session_id;
    byId("sync-pair-cert").textContent = sync.pairing.cert_sha256;
    byId("sync-pair-expires").textContent = sync.pairing.expires_at;
    byId("sync-pairing-json").value = sync.pairing_json || "";
  }
  byId("sync-copy-pairing").disabled = busy || !showPairing;

  const pending = connected && sync.running ? (sync.pending_requests || []) : [];
  byId("sync-pending-empty").hidden = pending.length > 0;
  if (canDom) {
    const pendingSig = JSON.stringify({ busy, pending });
    if (pendingSig !== lastPendingSig) {
      lastPendingSig = pendingSig;
      const box = byId("sync-pending-list");
      box.textContent = "";
      for (const req of pending) {
        const card = el("div", "sync-card");
        card.dataset.requestId = req.request_id;
        const head = el("div", "sync-card-head");
        head.appendChild(el("span", "sync-card-title", `${req.device_name}（配对设备 ID：${req.device_id}）`));
        const waiting = req.status === "awaiting_desktop_confirm";
        head.appendChild(
          el("span", waiting ? "sync-badge" : "sync-badge sync-badge-ok", waiting ? "等待核对短码并批准" : "已批准，等待手机领取")
        );
        card.appendChild(head);
        const sasRow = el("p", "", "核对短码（请确认手机屏幕一致）：");
        sasRow.appendChild(el("span", "sas-code", req.sas_code));
        card.appendChild(sasRow);
        if (waiting) {
          const actions = el("div", "actions");
          const approveBtn = el("button", "", "核对短码并批准");
          approveBtn.type = "button";
          approveBtn.disabled = busy;
          approveBtn.dataset.action = "sync-approve";
          approveBtn.addEventListener("click", () => syncAction("sync-approve", { request_id: req.request_id, sas_code: req.sas_code }));
          const rejectBtn = el("button", "secondary", "拒绝");
          rejectBtn.type = "button";
          rejectBtn.disabled = busy;
          rejectBtn.dataset.action = "sync-reject";
          rejectBtn.addEventListener("click", () => syncAction("sync-reject", { request_id: req.request_id }));
          actions.appendChild(approveBtn);
          actions.appendChild(rejectBtn);
          card.appendChild(actions);
        }
        box.appendChild(card);
      }
    }
  }

  const devices = sync.devices || [];
  const grantsByDev = new Map((sync.exchange_grants || []).map((g) => [g.paired_device_id, g]));
  const grantHistory = Array.isArray(sync.exchange_grant_history) ? sync.exchange_grant_history : [];
  const historyByDev = new Map();
  for (const h of grantHistory) {
    if (!h?.paired_device_id) continue;
    const arr = historyByDev.get(h.paired_device_id) || [];
    arr.push(h);
    historyByDev.set(h.paired_device_id, arr);
  }
  const devicesById = new Map(devices.map((d) => [d.device_id, d]));
  const currentDatasetId = trip?.dataset_id || null;
  const sourceOwnerBySrc = new Map();
  for (const g of sync.exchange_grants || []) {
    if (!g?.source_device_id) continue;
    if (currentDatasetId && g.dataset_id && g.dataset_id !== currentDatasetId) continue;
    const ownerDev = devicesById.get(g.paired_device_id);
    sourceOwnerBySrc.set(g.source_device_id, {
      paired_device_id: g.paired_device_id,
      device_name: ownerDev?.device_name || g.paired_device_id,
      status: ownerDev?.status || "active",
    });
  }
  for (const h of grantHistory) {
    if (!h?.source_device_id || sourceOwnerBySrc.has(h.source_device_id)) continue;
    if (currentDatasetId && h.dataset_id && h.dataset_id !== currentDatasetId) continue;
    const ownerDev = devicesById.get(h.paired_device_id);
    sourceOwnerBySrc.set(h.source_device_id, {
      paired_device_id: h.paired_device_id,
      device_name: ownerDev?.device_name || h.device_name || h.paired_device_id,
      status: ownerDev?.status || (h.end_reason === "revoked" ? "revoked" : "inactive"),
    });
  }
  const revokedOutboxCountByDev = new Map();
  for (const item of outboxItems) {
    if (item.classification === "undeliverable_revoked" && item.target_device_id) {
      revokedOutboxCountByDev.set(
        item.target_device_id,
        (revokedOutboxCountByDev.get(item.target_device_id) || 0) + 1
      );
    }
  }
  const observedMap = sync.observed_source_devices || {};
  byId("sync-devices-empty").hidden = devices.length > 0;
  if (canDom) {
    const devicesSig = JSON.stringify({
      busy,
      running: sync.running,
      devices,
      grants: sync.exchange_grants || [],
      grantHistory,
      observed: observedMap,
      outboxSummary,
      selectedTravelId: trip?.travel_id || null,
      selectedBranchId: trip?.branch_id || null,
      selectedTripTitle: trip?.title || null,
      selectedBranchTitle: trip?.branch_title || null,
      targetUnavailable,
      targetError,
      defaultSources: trip?.default_source_devices || [],
      receiptSources: trip?.receipt_source_devices || [],
    });
    if (devicesSig !== lastDevicesSig) {
      lastDevicesSig = devicesSig;
      const box = byId("sync-devices-list");
      box.textContent = "";
      for (const dev of devices) {
        const grant = grantsByDev.get(dev.device_id) || null;
        const observed = observedMap[dev.device_id] || null;
        const card = el("div", "sync-card");
        card.dataset.deviceId = dev.device_id;
        const head = el("div", "sync-card-head");
        head.appendChild(el("span", "sync-card-title", dev.device_name));
        const canReadSnapshot = Boolean(grant?.can_read_expense_snapshot);
        const canReadItinerary = Boolean(grant?.can_read_itinerary_snapshot);
        const datasetDiffers = Boolean(
          grant &&
            (grant.other_dataset ||
              (trip && grant.dataset_id && trip.dataset_id && grant.dataset_id !== trip.dataset_id))
        );
        const badgeText = dev.status === "revoked"
          ? "已撤销"
          : grant && datasetDiffers
            ? "活跃 · 授权于其他数据源（当前数据源未授权）"
            : grant
              ? `活跃 · 已授权旅行 · ${canReadSnapshot ? "消费快照可读" : "消费快照关闭"} · ${canReadItinerary ? "行程可读" : "行程关闭"}`
              : "活跃 · 未授权旅行";
        const badgeClass = dev.status === "revoked"
          ? "sync-badge sync-badge-danger"
          : grant && !datasetDiffers
            ? "sync-badge sync-badge-ok"
            : "sync-badge";
        head.appendChild(el("span", badgeClass, badgeText));
        card.appendChild(head);
        card.appendChild(
          el("p", "hint mono", `配对设备 ID（device_id，仅用于连接与撤销）：${dev.device_id}`)
        );
        if (grant) {
          const grantTripLabel = `${grant.travel_title || grant.travel_id} / ${grant.branch_title || grant.branch_id}`;
          card.appendChild(
            el(
              "p",
              "hint mono",
              `当前已授权目标：${grantTripLabel} · 业务来源 ID：${grant.source_device_id} · 旅行 ${grant.travel_id} · 分支 ${grant.branch_id} · 数据集 ${grant.dataset_id}`
            )
          );
          card.appendChild(
            el(
              "p",
              "hint",
              canReadSnapshot
                ? "整分支消费快照读取（独立只读权限）：已授予（可只读拉取该分支完整消费快照，不授予修改权限）。"
                : "整分支消费快照读取（独立只读权限）：未授予（默认关闭；单笔入账与回执查询不受影响）。"
            )
          );
          card.appendChild(
            el(
              "p",
              "hint",
              canReadItinerary
                ? "按天行程快照读取（独立只读权限）：已授予（可按天只读查看该分支行程与活动，不授予修改权限）。"
                : "按天行程快照读取（独立只读权限）：未授予（默认关闭；仅有消费权限时无法读取行程）。"
            )
          );
        } else if (dev.status === "active") {
          card.appendChild(el("p", "hint", "已配对但尚未授权旅行：此时提交消费、查询回执、读取消费快照与读取行程快照均会被拒绝（403）。请先核对下方待授权目标与手机业务来源 ID 再单独授权。"));
        } else if (dev.status === "revoked") {
          const hist = historyByDev.get(dev.device_id) || [];
          const lastHist = hist.length > 0 ? hist[hist.length - 1] : null;
          if (lastHist) {
            const histTripLabel = `${lastHist.travel_title || lastHist.travel_id} / ${lastHist.branch_title || lastHist.branch_id}`;
            card.appendChild(
              el(
                "p",
                "hint mono",
                `撤销前授权映射：${histTripLabel} · 业务来源 ID：${lastHist.source_device_id}` +
                  (dev.revoked_at ? ` · 撤销时间：${dev.revoked_at}` : "")
              )
            );
          }
          const revCount = revokedOutboxCountByDev.get(dev.device_id) || 0;
          card.appendChild(
            el(
              "p",
              revCount > 0 ? "sync-warn" : "hint",
              revCount > 0
                ? `该设备已撤销，当前目标分支有 ${revCount} 条关联桌面更正无法投递（账目、已确认回执与更正历史已保留；该设备无法领取，新配对设备亦不会收到）。`
                : "该设备已撤销，无法再读取或领取更正；既有账目与已确认回执保持不变。"
            )
          );
        }
        if (dev.status === "active") {
          const targetKey = trip ? `${dev.device_id}@${trip.dataset_id || ""}:${trip.travel_id}:${trip.branch_id}` : dev.device_id;
          const targetDiffers = Boolean(
            datasetDiffers ||
              (grant && trip && (grant.travel_id !== trip.travel_id || grant.branch_id !== trip.branch_id))
          );
          if (targetUnavailable) {
            const unavailWarn = el(
              "p",
              "sync-warn",
              targetError || "当前已选中的旅行已归档或分支不可用，已暂停新授权；请先在上方重新选择可用旅行与分支。"
            );
            unavailWarn.dataset.targetUnavailableWarn = "true";
            card.appendChild(unavailWarn);
          } else if (trip) {
            const preview = el(
              "p",
              "sync-target-preview",
              `授权前核对目标：${trip.title} / ${trip.branch_title || trip.branch_id}（旅行 ${trip.travel_id} · 分支 ${trip.branch_id} · 数据集 ${trip.dataset_id}）`
            );
            preview.dataset.authorizeTarget = `${trip.travel_id}:${trip.branch_id}`;
            card.appendChild(preview);
          }
          if (datasetDiffers && trip && grant) {
            const dsWarn = el(
              "p",
              "sync-warn",
              `提示：该设备原授权属于其他数据源（数据集 ${grant.dataset_id}），切换数据源不会自动转移旧授权；在当前数据源（${trip.dataset_id}）下该设备请求会被拒绝（403）。如需授权当前目标，请核对目标与权限后点击「改绑至当前目标」。`
            );
            dsWarn.dataset.datasetMismatchWarn = "true";
            card.appendChild(dsWarn);
          } else if (targetDiffers && trip) {
            const diffWarn = el(
              "p",
              "sync-warn",
              `提示：当前页面已切换至「${trip.title} / ${trip.branch_title || trip.branch_id}」，与该设备原授权「${grant.travel_title || grant.travel_id} / ${grant.branch_title || grant.branch_id}」不同；切换目标不会自动转移旧授权。如需改绑，请核对目标与权限后点击「改绑至当前目标」。`
            );
            diffWarn.dataset.targetMismatchWarn = "true";
            card.appendChild(diffWarn);
          }
          const grantRow = el("div", "sync-grant-row");
          const lbl = el("label", "", "业务来源设备 ID（operation.source_device_id，与配对 ID 独立）");
          const input = document.createElement("input");
          input.autocomplete = "off";
          input.placeholder = "请核对手机端业务来源 ID 后填写（不默认沿用配对 ID）";
          input.disabled = busy || !sync.running;
          input.dataset.sourceInput = dev.device_id;
          // NEVER silently default to dev.device_id when unauthorized!
          input.value = syncSourceDrafts.has(dev.device_id)
            ? syncSourceDrafts.get(dev.device_id)
            : (grant?.source_device_id || "");
          lbl.appendChild(input);
          grantRow.appendChild(lbl);

          const snapshotLabel = el("label", "check sync-snapshot-check");
          const snapshotChk = document.createElement("input");
          snapshotChk.type = "checkbox";
          snapshotChk.disabled = busy || !sync.running;
          snapshotChk.dataset.snapshotCheckbox = dev.device_id;
          snapshotChk.checked = syncSnapshotDrafts.has(targetKey)
            ? Boolean(syncSnapshotDrafts.get(targetKey))
            : (targetDiffers ? false : canReadSnapshot);
          snapshotChk.addEventListener("change", () => {
            syncSnapshotDrafts.set(targetKey, snapshotChk.checked);
          });
          snapshotLabel.appendChild(snapshotChk);
          snapshotLabel.appendChild(
            document.createTextNode("允许读取当前分支完整消费快照（只读，默认关闭）")
          );

          const itineraryLabel = el("label", "check sync-snapshot-check");
          const itineraryChk = document.createElement("input");
          itineraryChk.type = "checkbox";
          itineraryChk.disabled = busy || !sync.running;
          itineraryChk.dataset.itineraryCheckbox = dev.device_id;
          itineraryChk.checked = syncItineraryDrafts.has(targetKey)
            ? Boolean(syncItineraryDrafts.get(targetKey))
            : (targetDiffers ? false : canReadItinerary);
          itineraryChk.addEventListener("change", () => {
            syncItineraryDrafts.set(targetKey, itineraryChk.checked);
          });
          itineraryLabel.appendChild(itineraryChk);
          itineraryLabel.appendChild(
            document.createTextNode("允许按天读取当前分支行程快照（只读，默认关闭）")
          );

          const authBtn = el(
            "button",
            "",
            targetDiffers ? "改绑至当前目标" : (grant ? "更新旅行授权" : (isRuntimeSource ? "授权同步旅行" : "授权隔离旅行"))
          );
          authBtn.type = "button";
          authBtn.dataset.action = "sync-authorize";
          const sameIdWarn = el(
            "p",
            "sync-warn",
            "提示：当前填写与配对设备 ID 相同；请确认手机消费命令中的 operation.source_device_id 确实相同，否则授权后仍会返回 403。"
          );
          const syncAuthControls = () => {
            const val = input.value.trim();
            authBtn.disabled = busy || !sync.running || !val || !trip;
            sameIdWarn.hidden = !val || val !== dev.device_id;
          };
          syncAuthControls();
          input.addEventListener("input", () => {
            syncSourceDrafts.set(dev.device_id, input.value);
            syncAuthControls();
          });
          authBtn.addEventListener("click", () => {
            const val = input.value.trim();
            if (!val || !trip) return;
            syncSnapshotDrafts.delete(targetKey);
            syncItineraryDrafts.delete(targetKey);
            syncAction("sync-authorize", {
              device_id: dev.device_id,
              source_device_id: val,
              travel_id: trip.travel_id,
              branch_id: trip.branch_id,
              can_read_expense_snapshot: Boolean(snapshotChk.checked),
              can_read_itinerary_snapshot: Boolean(itineraryChk.checked),
            });
          });
          grantRow.appendChild(authBtn);
          card.appendChild(grantRow);
          card.appendChild(snapshotLabel);
          card.appendChild(itineraryLabel);
          card.appendChild(sameIdWarn);

          // Verifiable business source ID hints (never auto-bound; user verifies & clicks to fill).
          const sourcesBox = el("div", "sync-sources");
          sourcesBox.appendChild(
            el(
              "p",
              "hint",
              "可核对的业务来源 ID（点击「核对并填入」仅填入输入框，确认无误后再点授权）："
            )
          );
          const candidates = [];
          const seenSrc = new Set();
          const addCandidate = (srcId, label) => {
            if (!srcId || seenSrc.has(srcId)) return;
            seenSrc.add(srcId);
            candidates.push({ srcId, label });
          };
          if (observed?.source_device_id) {
            addCandidate(
              observed.source_device_id,
              `该设备最近试连上报（${observed.route}，授权前已拒绝）`
            );
          }
          for (const srcId of trip?.receipt_source_devices || []) {
            addCandidate(srcId, "本隔离旅行已有账本回执来源");
          }
          for (const srcId of trip?.default_source_devices || []) {
            addCandidate(srcId, "隔离旅行配置默认来源（context.json）");
          }
          const receiptSrcSet = new Set(trip?.receipt_source_devices || []);
          for (const item of candidates) {
            const owner = sourceOwnerBySrc.get(item.srcId);
            const belongsToOther = Boolean(owner && owner.paired_device_id !== dev.device_id);
            const unmappedHistorical = !owner && receiptSrcSet.has(item.srcId);
            const row = el("div", "sync-source-item");
            const desc = el("span", "");
            if (belongsToOther) {
              const ownerStatusLabel = owner.status === "revoked" ? "已撤销设备" : "其他已配对设备";
              desc.appendChild(
                el("span", "hint", `${item.label}（已归属${ownerStatusLabel}「${owner.device_name}」${owner.paired_device_id}，不可复用于新设备）：`)
              );
              desc.appendChild(el("span", "mono", item.srcId));
              row.appendChild(desc);
            } else if (unmappedHistorical) {
              desc.appendChild(
                el("span", "hint", `${item.label}（已有历史回执但未匹配当前配对映射，可能是旧版已撤权或外部来源，不可复用于新设备）：`)
              );
              desc.appendChild(el("span", "mono", item.srcId));
              row.appendChild(desc);
            } else {
              desc.appendChild(el("span", "hint", `${item.label}：`));
              desc.appendChild(el("span", "mono", item.srcId));
              row.appendChild(desc);
              const fillBtn = el("button", "secondary sync-source-btn", "核对并填入");
              fillBtn.type = "button";
              fillBtn.disabled = busy || !sync.running;
              fillBtn.dataset.fillSource = item.srcId;
              fillBtn.addEventListener("click", () => {
                input.value = item.srcId;
                syncSourceDrafts.set(dev.device_id, item.srcId);
                syncAuthControls();
                authBtn.focus();
              });
              row.appendChild(fillBtn);
            }
            sourcesBox.appendChild(row);
          }
          sourcesBox.appendChild(
            el(
              "p",
              "hint",
              "也可直接核对手机端同步页显示的业务来源 ID 后手动输入；或先让手机试连一次，授权前被拒后会在此展示其上报的业务 ID。"
            )
          );
          card.appendChild(sourcesBox);

          const actions = el("div", "actions");
          if (grant) {
            const snapBtn = el(
              "button",
              canReadSnapshot ? "secondary" : "",
              canReadSnapshot ? "撤销快照读取" : "授予快照读取"
            );
            snapBtn.type = "button";
            snapBtn.disabled = busy || !sync.running;
            snapBtn.dataset.action = canReadSnapshot ? "sync-snapshot-revoke" : "sync-snapshot-grant";
            snapBtn.addEventListener("click", () => {
              syncSnapshotDrafts.delete(dev.device_id);
              syncAction("sync-snapshot-permission", {
                device_id: dev.device_id,
                can_read_expense_snapshot: !canReadSnapshot,
              });
            });
            actions.appendChild(snapBtn);
            const itinBtn = el(
              "button",
              canReadItinerary ? "secondary" : "",
              canReadItinerary ? "撤销行程读取" : "授予行程读取"
            );
            itinBtn.type = "button";
            itinBtn.disabled = busy || !sync.running;
            itinBtn.dataset.action = canReadItinerary ? "sync-itinerary-revoke" : "sync-itinerary-grant";
            itinBtn.addEventListener("click", () => {
              syncItineraryDrafts.delete(dev.device_id);
              syncAction("sync-itinerary-snapshot-permission", {
                device_id: dev.device_id,
                can_read_itinerary_snapshot: !canReadItinerary,
              });
            });
            actions.appendChild(itinBtn);
          }
          const revokeBtn = el("button", "danger", "撤销设备");
          revokeBtn.type = "button";
          revokeBtn.disabled = busy || !sync.running;
          revokeBtn.dataset.action = "sync-revoke";
          revokeBtn.addEventListener("click", () => syncAction("sync-revoke", { device_id: dev.device_id }));
          actions.appendChild(revokeBtn);
          card.appendChild(actions);
        }
        box.appendChild(card);
      }
    }
  }

  const outboxSummaryEl = byId("sync-outbox-summary");
  const outboxListEl = byId("sync-outbox-list");
  if (outboxSummaryEl) {
    if (!outboxSummary || outboxSummary.total === 0) {
      outboxSummaryEl.textContent = "当前目标分支暂无桌面更正记录。";
    } else {
      const parts = [
        `授权有效（手机连接后可领取或确认） ${outboxSummary.deliverable} 条`,
        `设备已撤权无法投递 ${outboxSummary.undeliverable_revoked} 条`,
      ];
      if (outboxSummary.undeliverable_ungranted > 0) {
        parts.push(`投递权限不足 ${outboxSummary.undeliverable_ungranted} 条`);
      }
      if (outboxSummary.unknown_origin > 0) {
        parts.push(`旧记录归属不明（已保留） ${outboxSummary.unknown_origin} 条`);
      }
      parts.push(`已确认历史 ${outboxSummary.confirmed} 条`);
      const truncNote = outbox?.items_truncated
        ? `；当前列表已优先展示 ${outboxItems.length}/${outbox.items_total || outboxSummary.total} 条明细`
        : "";
      outboxSummaryEl.textContent = `${parts.join(" · ")}（账目、已确认回执与更正历史均完整保留${truncNote}）`;
    }
  }
  if (canDom && outboxListEl) {
    const outboxSig = JSON.stringify({ outboxSummary, outboxItems });
    if (outboxSig !== lastOutboxSig) {
      lastOutboxSig = outboxSig;
      outboxListEl.textContent = "";
      for (const item of outboxItems) {
        const card = el("div", "sync-card");
        card.dataset.operationId = item.operation_id;
        card.dataset.classification = item.classification;
        const head = el("div", "sync-card-head");
        const expLabel = item.expense_title
          ? `${item.expense_title}（${item.entity_id}）`
          : item.entity_id;
        head.appendChild(
          el("span", "sync-card-title", `${expLabel} · 更正为 ${formatYuan(item.amount_cents)}`)
        );
        let badgeClass = "sync-badge";
        let badgeText = "待核对";
        let detailText = "";
        if (item.classification === "deliverable") {
          badgeClass = "sync-badge sync-badge-ok";
          badgeText =
            item.delivery_state === "verification_pending"
              ? "已下发待确认 · 手机连接后可核验"
              : "待领取 · 手机连接后可接收";
          detailText =
            `目标设备「${item.target_device_name || item.target_device_id}」（${item.target_device_id}）仍具当前分支有效授权；` +
            `手机连接后可继续领取并确认此更正。`;
        } else if (item.classification === "undeliverable_revoked") {
          badgeClass = "sync-badge sync-badge-danger";
          const timingLabel =
            item.queued_timing === "after_revoke"
              ? "撤权后桌面新增更正"
              : item.queued_timing === "before_revoke"
                ? "撤权前已排队更正"
                : "设备已撤权";
          badgeText = `设备已撤权 · 无法投递（${timingLabel}）`;
          detailText =
            `归属设备「${item.target_device_name || item.target_device_id}」（${item.target_device_id}）` +
            (item.revoked_at ? `已于 ${item.revoked_at} 撤销` : "已撤销") +
            "；该设备无法领取，新配对设备亦不会收到此更正。已保留账目、已确认回执与更正历史。";
        } else if (item.classification === "undeliverable_ungranted") {
          badgeClass = "sync-badge";
          if (item.reason === "write_permission_disabled") {
            badgeText = "写入权限已关闭 · 暂无法投递";
            detailText =
              `设备「${item.target_device_name || item.target_device_id}」（${item.target_device_id}）当前未开启写入权限（can_write 关闭），无法领取或确认此更正；已保留记录。`;
          } else {
            badgeText = "设备未授权当前分支 · 暂无法投递";
            detailText =
              item.reason === "device_repaired_ungranted"
                ? `设备「${item.target_device_name || item.target_device_id}」已重新配对，尚未重新授权此分支；已保留记录。`
                : `设备「${item.target_device_name || item.target_device_id}」已改绑至其他分支，当前分支暂无法投递；已保留记录。`;
          }
        } else if (item.classification === "unknown_origin") {
          badgeClass = "sync-badge";
          badgeText = "旧记录归属不明 · 暂无法投递";
          detailText =
            item.reason === "origin_unverifiable"
              ? "该旧更正记录无法唯一确认原始手机新增回执，已按原样保留，不会向任何设备误投。"
              : "未在当前配对记录中匹配到该业务来源设备的配对映射，已按原样保留，不会向其他设备误投。";
        } else if (item.classification === "confirmed") {
          badgeClass = "sync-badge";
          badgeText = "已确认送达（历史保留）";
          detailText =
            `手机已确认（结果版本 ${item.confirmed_mobile_revision_id || "—"}` +
            (item.confirmed_at ? ` · ${item.confirmed_at}` : "") +
            "）。" +
            (item.target_device_status === "revoked"
              ? "原设备后续已撤销，此条已确认回执与账目历史保持不变。"
              : "");
        }
        head.appendChild(el("span", badgeClass, badgeText));
        card.appendChild(head);
        card.appendChild(
          el(
            "p",
            "hint mono",
            `操作 ID：${item.operation_id} · 业务来源：${item.owner_source_device_id || "归属不明"} · ` +
              `版本 ${item.expected_revision_id} → ${item.source_revision_id} · 队列状态：${item.delivery_state}`
          )
        );
        if (detailText) {
          card.appendChild(
            el("p", item.classification === "undeliverable_revoked" ? "sync-warn" : "hint", detailText)
          );
        }
        outboxListEl.appendChild(card);
      }
    }
  }
}
async function syncAction(name, body) {
  if (!connected || submitting || state?.busy) return;
  submitting = true; render();
  byId("operation").textContent = labels[name] || "正在处理同步操作…";
  try {
    await api(`/api/${name}`, body || {});
    if (name === "sync-start") syncDirty = false;
    await refresh();
  } catch (error) { state.error = error.message; showError(error.message); }
  finally { submitting = false; render(); }
}
function render() {
  if (!state || ended) return;
  const busy = !connected || Boolean(state.busy) || submitting;
  byId("mode").textContent = modes[state.mode] || state.mode;
  byId("project").textContent = state.project;
  byId("state-dir").textContent = state.state_dir;
  byId("fields").disabled = busy;
  const qa = byId("profile").value === "application-qa";
  byId("picker-hint").hidden = !state.picker_hint;
  byId("picker-hint").textContent = state.picker_hint || "";
  byId("picker-actions").hidden = !state.native_picker;
  for (const id of ["pick-env", "pick-db"]) {
    byId(id).hidden = !state.native_picker;
    byId(id).disabled = busy || (qa && id === "pick-env");
  }
  for (const id of ["pick-backup-target", "pick-restore-package", "pick-restore-target"]) byId(id).hidden = !state.native_picker;
  if (pendingPick && state.picked?.request_id === pendingPick) {
    const { kind, path } = state.picked;
    if (path && ["backup_parent", "restore_parent", "restore_package"].includes(kind)) {
      const slash = state.mode === "windows-native" ? "\\" : "/";
      const base = path.endsWith(slash) ? path : path + slash;
      const date = new Date().toISOString().replace(/[:.]/g, "-");
      if (kind === "restore_package") byId("restore-package").value = path;
      else if (kind === "backup_parent") byId("backup-target").value = base + "TravelFlow-backup-" + date;
      else byId("restore-target").value = base + "TravelFlow-copy-" + date;
    } else if (path) {
      byId(state.picked.kind === "env_file" ? "env-file" : "database").value = state.picked.path;
      dirty = true;
      byId("confirm").checked = false;
      byId("initialize").checked = false;
    }
    pendingPick = null;
  }
  byId("env-file").disabled = qa;

  if (state.preview?.confirmation !== lastConfirmation) {
    lastConfirmation = state.preview?.confirmation;
    byId("confirm").checked = false;
    byId("initialize").checked = false;
  }
  for (const id of ["inspect", "prepare", "exit"]) byId(id).disabled = busy;
  byId("operation").textContent = state.busy ? labels[state.busy] : "";
  const preview = dirty ? null : state.preview;
  byId("copy-fields").disabled = busy;
  byId("backup-source").textContent = preview?.selection.database || "请先预览配置与数据";
  byId("backup").disabled = busy || !preview?.database_exists || !byId("backup-target").value.trim();
  byId("restore").disabled = busy || !byId("restore-package").value.trim() || !byId("restore-target").value.trim();
  const result = state.data_result;
  byId("copy-result").textContent = result ? (result.kind === "backup" ? "备份已校验" : "副本已校验") + " · " + result.path : "";
  byId("use-copy").hidden = result?.kind !== "restore";
  byId("use-copy").disabled = busy;
  if (result?.kind === "backup" && result.path !== lastBackup) {
    lastBackup = result.path;
    byId("restore-package").value = result.path;
  }
  byId("preview").hidden = !preview;
  if (preview) {
    byId("preview-ports").textContent = `后端 ${preview.ports[0]} · 网页 ${preview.ports[1]}`;
    byId("preview-env").textContent = preview.selection.env_file;
    byId("preview-db").textContent = preview.selection.database;
    byId("preview-exists").textContent = preview.database_exists ? "已有数据库" : "数据库尚不存在";
    byId("preview-ready").textContent = preview.preparation.ready ? "已准备就绪" : preview.preparation.errors.join("；");
    byId("initialize-row").hidden = preview.database_exists || preview.selection.profile === "application-qa";
  }
  byId("start").disabled = busy || Boolean(state.state_error) || !preview || !preview.preparation.ready || !byId("confirm").checked || (!byId("initialize-row").hidden && !byId("initialize").checked);
  byId("recover").hidden = false;
  byId("recover").disabled = busy;
  byId("recovery").hidden = !state.recovery;
  byId("recovery").textContent = state.recovery ? state.recovery.message + (state.recovery.archives.length ? " 元数据保留位置：" + state.recovery.archives.join("；") : "") : "";
  const runtime = state.runtime;
  byId("stop").disabled = busy || (!runtime && !state.runtime_unverified);
  byId("runtime-details").hidden = !runtime;
  byId("open-app").hidden = !connected || !runtime?.ready;
  byId("runtime-state").textContent = !connected ? "管理连接未确认，以下是上次取得的数据；请等待重新核对。" : state.runtime_unverified ? "已有实例状态无法确认；请核对运行日志，保留现有状态。" : !runtime ? "尚未启动或已停止" : runtime.ready ? "旅行助手运行正常" : "服务健康检查未通过；可以查看错误或安全停止后重试";
  if (runtime) {
    const backend = runtime.services.find((service) => service.role === "backend");
    const frontend = runtime.services.find((service) => service.role === "frontend");
    const url = frontend ? `http://127.0.0.1:${frontend.port}` : "";
    byId("actual-env").textContent = runtime.selection.env_file || "无配置文件";
    byId("actual-db").textContent = backend?.database || runtime.selection.database;
    byId("web-address").textContent = url;
    byId("open-app").href = url;
    byId("health-time").textContent = runtime.checked_at ? new Date(runtime.checked_at * 1000).toLocaleString() : "等待健康检查";
  }
  renderSync(busy);
  showError(state.error || state.state_error);
}
async function refresh() {
  if (ended || refreshing) return;
  refreshing = true;
  try {
    state = await api("/api/state");
    connected = true;
    if (!loaded || (state.recovery?.reattached && state.recovery.id !== lastRecovery && !dirty)) {
      const saved = state.preferences;
      byId("profile").value = saved.profile || "";
      byId("env-file").value = saved.env_file || "";
      byId("database").value = saved.database || "";
      if (saved.ports) { byId("backend-port").value = saved.ports[0]; byId("frontend-port").value = saved.ports[1]; }
      loaded = true;
    }
    lastRecovery = state.recovery?.id;
    byId("connection").textContent = "已连接本机管理器";
    render();
    if (state.exit_ready) {
      await api("/api/close", {});
      ended = true;
      for (const button of document.querySelectorAll("button")) button.disabled = true;
      byId("connection").textContent = "服务已停止，管理器正在退出。可以关闭此页。";
      byId("operation").textContent = "";
    }
  } catch (error) {
    byId("connection").textContent = "无法连接本机管理器，请重新打开启动入口。";
    connected = false;
    byId("confirm").checked = false;
    byId("initialize").checked = false;
    render();
    showError(error.message);
  } finally { refreshing = false; }
}
async function action(name) {
  if (!connected || submitting || state?.busy) return;
  if (name === "prepare" && !window.confirm("将安装锁定依赖并构建应用，可能需要联网。是否开始准备？")) return;
  if (name === "recover" && !window.confirm("将核对实例归属与运行锁，仅保留并归档可确认无持锁管理器的旧控制状态；不会移动数据库或自动重启。是否继续？")) return;
  if (name === "exit" && !window.confirm("将停止旅行助手并退出管理器。是否继续？")) return;
  submitting = true; render();
  byId("operation").textContent = labels[name];
  try {
    let body = {};
    if (name === "inspect") body = payload();
    if (name === "start") body = { confirmation: state.preview.confirmation, initialize_database: byId("initialize").checked };
    if (name === "backup") body = { confirmation: state.preview.confirmation, target: byId("backup-target").value.trim() };
    if (name === "restore") body = { package: byId("restore-package").value.trim(), target: byId("restore-target").value.trim() };
    await api(`/api/${name}`, body);
    if (name === "inspect") { dirty = false; byId("confirm").checked = false; byId("initialize").checked = false; }
    if (name === "exit") {
      // Polling continues until shutdown is confirmed; acceptance is not completion.
      byId("operation").textContent = labels.exit;
    }
    await refresh();
  } catch (error) { state.error = error.message; showError(error.message); }
  finally { submitting = false; render(); }
}
for (const id of ["inspect", "prepare", "start", "stop", "exit", "recover", "backup", "restore"]) byId(id).addEventListener("click", () => action(id));
for (const id of ["profile", "env-file", "database", "backend-port", "frontend-port"]) byId(id).addEventListener("input", () => { dirty = true; byId("confirm").checked = false; byId("initialize").checked = false; render(); });
byId("profile").addEventListener("change", () => { byId("database").value = ""; render(); });
byId("use-copy").addEventListener("click", () => {
  byId("database").value = state.data_result.path;
  byId("database").dispatchEvent(new Event("input"));
  byId("inspect").focus();
});
for (const id of ["backup-target", "restore-package", "restore-target"]) byId(id).addEventListener("input", render);
for (const id of ["confirm", "initialize"]) byId(id).addEventListener("change", render);
byId("theme").addEventListener("change", () => { document.documentElement.dataset.theme = byId("theme").value; });
refresh();
setInterval(refresh, 2000);
function recheckConnection() {
  if (ended || document.visibilityState === "hidden") return;
  connected = false;
  byId("confirm").checked = false;
  byId("initialize").checked = false;
  byId("connection").textContent = "正在重新核对本机管理器…";
  render();
  refresh();
}
document.addEventListener("visibilitychange", recheckConnection);
window.addEventListener("focus", recheckConnection);

for (const [id, kind] of [["pick-env", "env_file"], ["pick-db", "database"], ["pick-backup-target", "backup_parent"], ["pick-restore-package", "restore_package"], ["pick-restore-target", "restore_parent"]]) {
  byId(id).addEventListener("click", async () => {
    if (!connected || submitting || state?.busy) return;
    submitting = true; render();
    pendingPick = crypto.randomUUID();
    try { await api("/api/pick", { kind, request_id: pendingPick }); await refresh(); }
    catch (error) { pendingPick = null; state.error = error.message; }
    finally { submitting = false; render(); }
  });
}
for (const id of ["sync-bind-host", "sync-port", "sync-san-ips"]) {
  byId(id).addEventListener("input", () => { syncDirty = true; });
}
byId("sync-start").addEventListener("click", () => syncAction("sync-start", {
  bind_host: byId("sync-bind-host").value.trim(),
  port: Number(byId("sync-port").value || 0),
  san_ips: byId("sync-san-ips").value.trim(),
}));
byId("sync-stop").addEventListener("click", () => syncAction("sync-stop", {}));
byId("sync-open-pairing").addEventListener("click", () => syncAction("sync-open-pairing", { ttl_seconds: 120 }));
byId("sync-use-trip-db")?.addEventListener("click", () => {
  const sync = state?.sync;
  const syncDb = sync?.trip?.database || (sync?.trip_db_exists ? sync?.trip_db : "");
  if (
    !syncDb ||
    state?.runtime ||
    state?.runtime_unverified ||
    state?.state_error ||
    sync?.target_unavailable
  ) {
    return;
  }
  byId("profile").value = "application-qa";
  byId("env-file").value = "";
  byId("database").value = syncDb;
  dirty = true;
  byId("confirm").checked = false;
  byId("initialize").checked = false;
  render();
  action("inspect");
});
byId("sync-trip-select")?.addEventListener("change", () => {
  const tid = byId("sync-trip-select").value;
  const trips = state?.sync?.available_trips || [];
  const chosen = trips.find((t) => t.travel_id === tid);
  const firstBid = chosen?.branches?.[0]?.branch_id || "";
  syncTargetDraft = { travel_id: tid, branch_id: firstBid };
  lastTripsSig = null;
  render();
});
byId("sync-branch-select")?.addEventListener("change", () => {
  syncTargetDraft = {
    travel_id: byId("sync-trip-select").value,
    branch_id: byId("sync-branch-select").value,
  };
  render();
});
byId("sync-apply-target")?.addEventListener("click", () => {
  const tid = byId("sync-trip-select")?.value;
  const bid = byId("sync-branch-select")?.value;
  if (!tid || !bid) return;
  syncTargetDraft = null;
  lastTripsSig = null;
  syncAction("sync-select-target", { travel_id: tid, branch_id: bid });
});
byId("sync-enable-trip-select")?.addEventListener("change", () => {
  const rtSrc = state?.sync?.runtime_source;
  const tid = byId("sync-enable-trip-select").value;
  const chosen = (rtSrc?.trips || []).find((t) => t.travel_id === tid);
  const firstBid = chosen?.branches?.[0]?.branch_id || "";
  syncEnableDraft = { database: rtSrc?.database || "", travel_id: tid, branch_id: firstBid };
  syncSourcePreviewDirty = true;
  lastRuntimeTripsSig = null;
  render();
});
byId("sync-enable-branch-select")?.addEventListener("change", () => {
  const rtSrc = state?.sync?.runtime_source;
  syncEnableDraft = {
    database: rtSrc?.database || "",
    travel_id: byId("sync-enable-trip-select").value,
    branch_id: byId("sync-enable-branch-select").value,
  };
  syncSourcePreviewDirty = true;
  render();
});
byId("sync-enable-backup-dir")?.addEventListener("input", () => {
  syncSourcePreviewDirty = true;
  render();
});
for (const id of ["sync-enable-confirm", "sync-enable-restored-copy"]) {
  byId(id)?.addEventListener("change", render);
}
byId("sync-preview-source")?.addEventListener("click", () => {
  const tid = byId("sync-enable-trip-select")?.value;
  const bid = byId("sync-enable-branch-select")?.value;
  const backupDir = (byId("sync-enable-backup-dir")?.value || "").trim();
  if (!tid || !bid) return;
  syncSourcePreviewDirty = false;
  syncAction("sync-preview-source", { travel_id: tid, branch_id: bid, backup_dir: backupDir });
});
byId("sync-enable-submit")?.addEventListener("click", () => {
  const prev = state?.sync?.source_preview;
  if (!prev?.confirmation) return;
  syncAction("sync-enable-source", {
    confirmation: prev.confirmation,
    allow_restored_copy: Boolean(byId("sync-enable-restored-copy")?.checked),
  });
});
for (const id of ["sync-switch-isolated", "sync-switch-isolated-alt"]) {
  byId(id)?.addEventListener("click", () => {
    syncTargetDraft = null;
    lastTripsSig = null;
    syncAction("sync-switch-source", { source_mode: "isolated" });
  });
}
for (const [id, enabled] of [["sync-v020-enable", true], ["sync-v020-disable", false]]) {
  byId(id)?.addEventListener("click", () => {
    const sourceDatasetId = state?.sync?.source_dataset_id;
    if (sourceDatasetId) {
      syncAction("sync-v020-candidate", { enabled, source_dataset_id: sourceDatasetId });
    }
  });
}
byId("sync-goto-isolated-entry")?.addEventListener("click", () => {
  const target = byId("sync-start") && !byId("sync-start").disabled ? byId("sync-start") : byId("sync-heading");
  target?.scrollIntoView?.({ behavior: "smooth", block: "center" });
  target?.focus?.();
});
byId("sync-copy-pairing").addEventListener("click", async () => {
  const text = byId("sync-pairing-json").value;
  if (!text) return;
  try {
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
    byId("sync-copy-status").textContent = "已复制配对资料 JSON";
  } catch {
    byId("sync-copy-status").textContent = "请手动选中上方文本框复制";
  }
});
