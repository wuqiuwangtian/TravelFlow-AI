# 真实管理页连接运行中普通应用启用同步的双端验收记录（路线图第 13 项）

- **验证日期**：2026-12-06（本地时间 23:54–23:56 +08:00）
- **验证分支**：`antigravity/sync-existing-trip-entry`（基于 `24e5ec0` 返修，契约基线 `1fb0ca7` 未变更）
- **边界声明**：本次双端验收全程使用独立临时目录、虚构双旅行数据（`虚构苏州三日游` 含主分支与非主分叉分支 `虚构园林备选`、`虚构南京两日游`）与隔离虚构 `.env`（仅本地/占位配置），未读取任何个人数据库、个人 `.env` 或真实密钥；临时进程与临时目录在验证结束后均已停止并清理。

## 1. 返修项自动化回归覆盖

1. **旧服务目录锁（`server.lock`）未释放时的停服确认守卫**
   - 场景：真实同步服务运行并持有 `pairing-state/server.lock`，模拟 `/control/health` 无响应（同时覆盖持有子进程句柄与重开后的无 `_proc` 管理器两种实例）。
   - 验证：`enable_runtime_source`（`sync-enable-source`）与 `switch_source_mode`（`sync-switch-source`）均拒绝执行，返回 `无法确认旧同步服务已完全停止（同步状态目录锁仍被占用或进程尚未退出）；已保留当前配置、授权和数据库状态`，原 `sync-config.json`、既有设备授权与目标新库（保持 `unenabled`）均未被改写；`snapshot()` 同步上报 `service_lock_held=true` / `service_stop_unverified=true`（管理页禁用切源与确认启用按钮，保留「停止同步服务」可重试）。
   - 正常调用 `stop()` 确认释放 `server.lock` 后，重新执行切回隔离库与原库启用均正常成功。
   - 覆盖用例：
     - [test_console_source_sync_entry.py](../../../backend/tests/test_console_source_sync_entry.py)（`test_lock_held_with_unresponsive_health_blocks_enable_and_switch_until_real_stop`）
     - [test_console.py](../../../desktop/tests/test_console.py)（`test_console_lock_held_and_handoff_detection_guards`，WSL 与 Windows 原生双端通过）
     - [desktop-console.test.mjs](../../../scripts/desktop-console.test.mjs)（UI 禁用与提示测试）
2. **隔离库（`kind=handoff, status=enabled`）识别修正**
   - 场景：运行中的正常应用打开了隔离测试旅行库，底层 `inspect_sync_database()` 返回 `kind="handoff", status="enabled"`。
   - 验证：`inspect_runtime_source()` 直接识别 `is_handoff=true`、`status="handoff"`、`can_enable=false`，`preview_source_sync()` 在预览阶段即直接拒绝并引导使用已有隔离测试旅行同步入口；管理页隐藏原库启用表单与预览框，展示明确提示与直达/切回隔离测试旅行入口按钮。
   - 覆盖用例：
     - [test_console_source_sync_entry.py](../../../backend/tests/test_console_source_sync_entry.py)（`test_handoff_database_in_running_app_rejected_at_inspect_and_preview`）
     - [test_console.py](../../../desktop/tests/test_console.py)（`test_console_lock_held_and_handoff_detection_guards`，WSL 与 Windows 原生双端通过）
     - [desktop-console.test.mjs](../../../scripts/desktop-console.test.mjs)（`kind=handoff` 页面直指隔离入口测试）

## 2. 真实管理页 + 实际启动普通应用双端实测结果

两端均采用**零 mock**链路：通过真实 `open_console(..., browser=False)` 启动本机管理服务器，由真实无头浏览器（WSL：Playwright Chromium；Windows 原生：Playwright + 本机 Microsoft Edge）打开管理页 URL，在页面中填写临时虚构 `.env` 与临时数据库并点击「预览」→「确认」→「启动旅行助手」，启动真实的 `profile=application`（`desktop/backend.py serve` + `next start`），再走通**非主分支选择 → 已占用备份目录失败 → 更换新目录重试并校验 D1 备份 → 启用 → 配对与授权 → 手机建账与真实后端更正（含 1 条已确认 + 1 条待发）→ 停服重开验证仍指原库 → 切回隔离库并核对旧授权隔离与切源前后账本/回执/更正队列**。

### 2.1 总览对比

| 核对项 | WSL（Linux / Chromium） | Windows 原生（Windows 64-bit / Edge） |
| :--- | :--- | :--- |
| 运行模式与实测时间 | `wsl`（2026-12-06T15:54:19Z – 15:54:52Z，35s） | `windows-native`（2026-12-06T15:54:49Z – 15:55:29Z，46s） |
| 真实普通应用网页地址 | `http://127.0.0.1:56963` | `http://127.0.0.1:13028` |
| 应用实报数据库（`#actual-db` 与 `#sync-runtime-db` 一致） | `/tmp/tf-item13-real-app-87jifomp/app-data/travel.sqlite` | `C:\Users\yygqy\AppData\Local\Temp\tf-item13-real-app-3mnoz01n\app-data\travel.sqlite` |
| 选中目标（非主分支） | `虚构苏州三日游`（`a67aae30fdae`） / `虚构园林备选`（`83da686a0d80`） | `虚构苏州三日游`（`1dd20bb2c482`） / `虚构园林备选`（`5ca8aac65015`） |
| 备份失败后状态 | 页面报错 `启用前备份失败，原库仍保持未启用状态：目标已存在，请为本次操作选择一个新的目录。`；库保持 `unenabled`，原目录文件完好 | 页面报错 `启用前备份失败，原库仍保持未启用状态：目标已存在，请为本次操作选择一个新的目录。`；库保持 `unenabled`，原目录文件完好 |
| 重试后实际备份位置（D1 校验通过） | `/tmp/tf-item13-real-app-87jifomp/verified-pre-enable-backup` | `C:\Users\yygqy\AppData\Local\Temp\tf-item13-real-app-3mnoz01n\verified-pre-enable-backup` |
| 实际备份校验 SHA-256 | `61897bfcdb3536a0c4f928237150bf1a49f0f05cc350b1f85acacde030567265` | `204f88b9018071ba380ca149e224e615fa0f510fdca026bb3fc24a6e3234934e` |
| 原库数据集身份（`dataset_id`） | `ds-f17c1951ffea8c0346bb2322725b7cf5` | `ds-b4af2854ca15d8a7dfc8959f08d261a5` |
| 关闭并重开新 `Console`（无运行中应用） | `#sync-source-mode` 仍为 `旅行助手原库（已显式启用同步）`，`#sync-db` 指向原库，`#sync-backup-path` 展示同一已校验备份，`#sync-ledger` 仍为 `36.50 元（3650 分）` | `#sync-source-mode` 仍为 `旅行助手原库（已显式启用同步）`，`#sync-db` 指向原库，`#sync-backup-path` 展示同一已校验备份，`#sync-ledger` 仍为 `36.50 元（3650 分）` |
| 切回隔离库后旧手机访问 `/exchange/scope` | HTTP `403`（`exchange_not_authorized`），页面标注 `授权于其他数据源（当前数据源未授权）` 与 `切换数据源不会自动转移旧授权` | HTTP `403`（`exchange_not_authorized`），页面标注 `授权于其他数据源（当前数据源未授权）` 与 `切换数据源不会自动转移旧授权` |

### 2.2 切源前后的账本、回执与更正队列核对

#### WSL 实测明细
- **切源前（`source_mode = runtime_source`，`dataset_id = ds-f17c1951ffea8c0346bb2322725b7cf5`）**
  - 原库目标非主分支 `虚构园林备选`（`83da686a0d80`，head `aa7950dade14`）：
    - **账本**：2 笔消费，共 `3650` 分（`36.50` 元）—— `exp-real-1`（`园林船票`，手机 `1723` 分 → 真实后端 `PUT` 更正为 `2150` 分）+ `exp-real-2`（`古镇茶水`，手机 `1280` 分 → 真实后端 `PUT` 更正为 `1500` 分）。
    - **回执（`exchange_operation_receipts`）**：2 条（`op-real-create-1` → `03d145decc9d`、`op-real-create-2` → `6048153638ca`，均为 `expense.create` / `changed` / `received`）。
    - **更正队列（`exchange_outbound_operations`）**：2 条 —— `op-desktop-patch-16c0df561b56`（`exp-real-1`，`delivery_state = confirmed`，`confirmed_effect = changed`）+ `op-desktop-patch-ba8c459ff450`（`exp-real-2`，`delivery_state = unsent`）；管理页显示 `授权有效可发 1 / 已撤权无法投递 0 / 已确认 1`。
  - 原库未选主分支（`4c77534b1536`）：1 笔 `8635` 分，0 条回执，0 条更正队列（未受影响）。
  - 原库另一旅行 `虚构南京两日游`（`65bd81397463`）：1 笔 `5500` 分，0 条回执，0 条更正队列（未受影响）。
- **切源后（`source_mode = isolated`，切回 `lan-sync/trip/travel.sqlite`，`kind = handoff`，`dataset_id = p3-d1-handoff-dataset`）**
  - 原库（`app-data/travel.sqlite`）：目标非主分支仍为 2 笔 `3650` 分、2 条回执、2 条更正队列（`1 confirmed` + `1 unsent`），主分支 `8635` 分与 `虚构南京两日游` `5500` 分完全保持不变。
  - 隔离库（`console-state/lan-sync/trip/travel.sqlite`，分支 `f4f921d01f4e`，head `9639db1eb3b8`）：1 笔基线虚构消费 `8635` 分（`d1-fictional-lunch` / `虚构午餐`）、0 条回执、0 条更正队列；管理页显示 `当前目标分支暂无桌面更正记录。`。
  - 旧手机（原库授权设备）访问隔离库 `/exchange/scope`：HTTP `403 exchange_not_authorized`。

#### Windows 原生实测明细
- **切源前（`source_mode = runtime_source`，`dataset_id = ds-b4af2854ca15d8a7dfc8959f08d261a5`）**
  - 原库目标非主分支 `虚构园林备选`（`5ca8aac65015`，head `b5256bd620a7`）：
    - **账本**：2 笔消费，共 `3650` 分（`36.50` 元）—— `exp-real-1`（`园林船票`，`2150` 分）+ `exp-real-2`（`古镇茶水`，`1500` 分）。
    - **回执（`exchange_operation_receipts`）**：2 条（`op-real-create-1` → `82444b387ad8`、`op-real-create-2` → `b1a3052e4d64`，均为 `expense.create` / `changed` / `received`）。
    - **更正队列（`exchange_outbound_operations`）**：2 条 —— `op-desktop-patch-d232c76005d9`（`exp-real-1`，`delivery_state = confirmed`，`confirmed_effect = changed`）+ `op-desktop-patch-7897500f975f`（`exp-real-2`，`delivery_state = unsent`）；管理页显示 `授权有效可发 1 / 已撤权无法投递 0 / 已确认 1`。
  - 原库未选主分支（`967041270779`）：1 笔 `8635` 分，0 条回执，0 条更正队列（未受影响）。
  - 原库另一旅行 `虚构南京两日游`（`cd577d179ba6`）：1 笔 `5500` 分，0 条回执，0 条更正队列（未受影响）。
- **切源后（`source_mode = isolated`，切回 `lan-sync\trip\travel.sqlite`，`kind = handoff`，`dataset_id = p3-d1-handoff-dataset`）**
  - 原库（`app-data\travel.sqlite`）：目标非主分支仍为 2 笔 `3650` 分、2 条回执、2 条更正队列（`1 confirmed` + `1 unsent`），主分支 `8635` 分与 `虚构南京两日游` `5500` 分完全保持不变。
  - 隔离库（`console-state\lan-sync\trip\travel.sqlite`，分支 `f4f921d01f4e`，head `9639db1eb3b8`）：1 笔基线虚构消费 `8635` 分（`d1-fictional-lunch` / `虚构午餐`）、0 条回执、0 条更正队列；管理页显示 `当前目标分支暂无桌面更正记录。`。
  - 旧手机（原库授权设备）访问隔离库 `/exchange/scope`：HTTP `403 exchange_not_authorized`。

## 3. 自动化复跑命令摘要

- 后端全量相关 pytest（WSL）：`(cd backend && .venv/bin/pytest -vv tests/test_console_source_sync_entry.py tests/test_outbound_revocation_classification.py tests/test_source_sync_pre_enable_backup.py tests/test_source_sync_identity.py)`
- 控制台单元测试（WSL / Windows 原生双端）：`python -m unittest desktop.tests.test_console.ConsoleTests.test_console_lock_held_and_handoff_detection_guards desktop.tests.test_console.ConsoleTests.test_console_runtime_source_preview_backup_retry_reopen_and_switch_isolation -v`
- 管理页前端交互测试：`node --test scripts/desktop-console.test.mjs`
- 契约与文档链接检查：`node scripts/check-contracts.mjs --baseline 1fb0ca72e5e4c7d3cb38cc0061529cba63ac4da9 && node scripts/check-docs-links.mjs`
