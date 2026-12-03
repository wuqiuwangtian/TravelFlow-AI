# 只读授权范围查询契约候选（0.1.0-candidate.1）

- **契约标识**：`travelflow.exchange-scope-candidate`
- **候选版本**：`0.1.0-candidate.1`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联合评审；冻结前不改变既有 `ledger-v1`、`expense-create-*`、`expense-patch-candidate*`、`expense-snapshot-candidate` 及 `itinerary-day-snapshot-candidate` 目录）
- **权威仓库**：`TravelFlow-AI`（基线提交 `a9fd318`）
- **依赖基线**：`travelflow.expense-create 0.1.0`（`p1-host-intent-c14n-1` 规范化摘要规则）

## 1. 目标与边界

本候选定义桌面端在既有隔离旅行与已配对 HTTPS 服务上新增的只读端点 **`GET /exchange/scope`**，使已配对手机仅凭自身活跃凭据即可查询桌面当前实际授予本机的权威作用域（数据集、旅行 ID 与可读名称、分支 ID 与可读名称、业务来源设备 ID 及 4 项显式布尔权限）。

这一入口为手机端在恢复联网或前台重连时提供权威核对依据：

- **核对一致才继续发送待发记录**：仅当 `GET /exchange/scope` 返回 `200 OK`、返回中的 `(dataset_id, travel_id, branch_id, source_device_id)` 与手机本机绑定目标完全一致且 `permissions.can_write === true` 时，手机才继续发送本机为该旅行保存的待发消费命令。
- **目标变化、无授权、撤权或目标失效时保留本机缓存与待发**：若 `GET /exchange/scope` 返回不同的 `(dataset_id, travel_id, branch_id)`（或 `source_device_id`），或返回 `401` / `403` / `404` / `409` / `503`，手机**不得**将原旅行保存的待发命令发往新目标，也不得覆盖旧旅行本地缓存，应保留原待发与缓存并提示用户核对。
- **保留既有五字段配对格式**：本候选不改变管理页向手机提供的五字段配对资料 `bundle.trip`（`title`、`dataset_id`、`travel_id`、`branch_id`、`current_revision_id`），也不改变既有消费写入、反向更正及两类快照契约。

## 2. 鉴权、作用域与失败闭合规则

- **请求方式与路径**：`GET /exchange/scope`（固定证书指纹 HTTPS，请求头携带 `Authorization: Bearer <device_token>` 与 `X-Device-Id: <paired_device_id>`）。严格精确匹配路径，拒绝任何查询参数覆盖目标（如 `/exchange/scope?travel_id=...` 返回 `404 not_found`）。
- **只读不变式**：成功响应顶层固定 `"access_mode": "read_only"`；查询在单个 SQLite WAL 只读事务（`PRAGMA query_only=ON`）内执行，绝不写库、不创建或变更授权。
- **与管理页选旅解耦**：`GET /exchange/scope` 严格以服务端 `device_exchange_grants` 绑定到当前活跃凭据的记录为唯一权威来源。管理页通过 `/api/sync-select-target` 切换当前选中的旅行／分支时，不会自动转移旧设备授权，旧设备调用 `GET /exchange/scope` 仍返回原授权；仅当桌面显式改绑该设备授权（`/api/sync-authorize` → `/control/devices/bind-exchange`）后，查询结果才反映新目标。
- **服务重启持久一致**：授权记录持久保存在 `pairing.sqlite`，隔离旅行与分支名称读取自 `travel.sqlite`；服务停止并重启后，已配对设备凭原地址、端口、证书指纹与凭据查询 `GET /exchange/scope`，返回相同的授权作用域与 `scope_sha256`。
- **零跨旅信息泄露（失败闭合）**：在未认证、未授权、已撤权、交换未启用、目标已删除或目标已归档／无有效版本时，响应体仅含 `{"ok": false, "error": "..."}`，绝不包含 `scope` 字段，也绝不返回或回退到隔离库中的任何其他旅行或分支信息。

| 场景 | HTTP 状态 | 桌面响应 | 移动规划行为 |
| --- | --- | --- | --- |
| 已配对且已获有效授权（目标未归档且分支存在有效版本） | `200` | `{"ok": true, "access_mode": "read_only", "scope": {...}}` | 核对 `(dataset_id, travel_id, branch_id, source_device_id)` 与权限；一致才允许发送对应待发或按权限拉取快照；不一致则暂停发送并保留旧缓存与待发 |
| 缺少或错误 Bearer 凭据 / `X-Device-Id` | `401` | `{"ok": false, "error": "unauthorized"}` | 停止发送，保留本机缓存与待发，提示重新配对 |
| 已配对但桌面尚未授权旅行 | `403` | `{"ok": false, "error": "exchange_not_authorized"}` | 暂停发送，保留本机缓存与待发，等待桌面单独授权 |
| 设备已被桌面撤销 | `403` | `{"ok": false, "error": "device_revoked"}` | 停止自动同步与发送，保留本机缓存与待发 |
| 已授权的旅行或分支已在隔离库中删除 | `404` | `{"ok": false, "error": "target_not_found"}` | 暂停发送，保留本机缓存与待发，提示桌面目标已失效 |
| 已授权的旅行已归档（`archived = 1`）或分支无有效提交版本／计划 | `409` | `{"ok": false, "error": "target_unavailable"}` | 暂停发送，保留本机缓存与待发，提示桌面目标不可用 |
| 服务未启用隔离旅行交换（未传 `--trip-db`） | `503` | `{"ok": false, "error": "exchange_not_enabled"}` | 暂停发送，保留本机缓存与待发 |

## 3. 成功响应结构

```json
{
  "ok": true,
  "contract_id": "travelflow.exchange-scope-candidate",
  "contract_version": "0.1.0-candidate.1",
  "shared_contract_version": null,
  "access_mode": "read_only",
  "scope": {
    "paired_device_id": "android-paired-1",
    "source_device_id": "android-business-1",
    "dataset_id": "p3-d1-handoff-dataset",
    "travel_id": "92ba6a148a17",
    "travel_title": "北京三日游",
    "branch_id": "f4f921d01f4e",
    "branch_title": "主方案",
    "permissions": {
      "can_write": true,
      "can_lookup_receipt": true,
      "can_read_expense_snapshot": false,
      "can_read_itinerary_snapshot": false
    },
    "scope_sha256": "<64-hex>"
  }
}
```

- `permissions` 内四项字段必须均为严格 JSON 布尔值（`true` / `false`，禁止 `0` / `1`）。
- 即使设备仅获消费写入／回执查询权限（两项快照读取均为 `false`），或仅获快照只读权限（`can_write: false`），只要存在有效授权行即可查询 `GET /exchange/scope` 以准确获取自身权限。
- `travel_title` 与 `branch_title` 实时读取自隔离库 `sessions.title` 与 `branches.title`（同一只读事务内确认 `sessions.archived = 0` 且分支存在有效版本与计划）；名称为空时失败关闭返回 `409 target_unavailable`。

## 4. 规范化摘要（`scope_sha256`）

沿用 `p1-host-intent-c14n-1` UTF-16 键排序规则，对不含 `scope_sha256` 的 `scope` 对象包装为：

```json
{"canonical_profile":"p1-host-intent-c14n-1","channel":"exchange_scope","intent":{...}}
```

以无空格 UTF-8 JSON 编码计算 SHA-256 十六进制小写摘要，作为 `scope.scope_sha256`。固定向量摘要见 [canonical-digests.json](./canonical-digests.json)，固定正反例见 [normative-vectors.json](./normative-vectors.json)，结果映射见 [result-mapping.json](./result-mapping.json)。

## 5. 复跑入口

```sh
# 1. 契约清单、规范化摘要、只读不变量、拒绝零泄露与基线保护检查
node scripts/check-contracts.mjs --baseline a9fd31813b03ba642a0ffc37fa3fb4bb585a02b1
node --test scripts/check-contracts.test.mjs scripts/desktop-console.test.mjs

# 2. GET /exchange/scope 规范向量、双旅切选/显式改绑/无授权/撤权/目标失效/重启回归
(cd backend && .venv/bin/pytest -vv tests/test_exchange_scope.py)

# 3. 桌面管理控制台 + 参考 HTTPS 客户端双旅选旅、改绑与重启重开全链路
TRAVELFLOW_SYNC_PYTHON=backend/.venv/bin/python python3 -m unittest desktop.tests.test_console desktop.tests.test_lan_pairing -v

# 4. 隔离 CLI 授权范围查询入口（仅限隔离交接库，拒绝无关 SQLite）
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py init-trip --work-dir <work-dir> --with-second-trip
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py exchange-scope \
  --database <work-dir>/travel.sqlite \
  --scope <work-dir>/scope.json \
  --travel-id 92ba6a148a17 \
  --branch-id f4f921d01f4e \
  --source-device-id mobile-handoff-device-1
```
