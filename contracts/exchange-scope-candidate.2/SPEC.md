# 授权版本绑定与只读作用域查询契约候选（0.1.0-candidate.2）

- **契约标识**：`travelflow.exchange-scope-candidate`
- **候选版本**：`0.1.0-candidate.2`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联合评审；冻结前不改变既有 `ledger-v1`、`expense-create-*`、`expense-patch-candidate*`、`expense-snapshot-candidate`、`itinerary-day-snapshot-candidate` 及 `exchange-scope-candidate` `0.1.0-candidate.1` 目录）
- **权威仓库**：`TravelFlow-AI`（基线提交 `3344124`）
- **依赖基线**：`travelflow.expense-create 0.1.0`（`p1-host-intent-c14n-1` 规范化摘要规则）、`travelflow.exchange-scope-candidate 0.1.0-candidate.1`

## 1. 目标与解决的竞态窗口

在 `0.1.0-candidate.1` 中，手机端先调用 `GET /exchange/scope` 核对授权目标，随后再发起业务请求；若桌面端在两次请求之间（或并发执行期间）改绑目标或撤销设备，后续业务请求（尤其是无目标参数的 `POST /exchange/expense-patch/pull` 与只读快照）仍可能命中新目标或推进新分支的待发更正队列。

本候选通过两项最小增量彻底闭合该窗口，同时**完全保留既有手机协议（`e2f5405` / `1cb57ff`）与五字段配对资料**：

1. **`GET /exchange/scope` 版本协商返回 `grant_version`**：新版手机在 `GET /exchange/scope` 请求头携带 `X-Exchange-Scope-Version: 0.1.0-candidate.2`，响应 `scope` 内新增严格单调的授权版本字段 `grant_version`（纳入 `scope_sha256` 摘要保护）。省略该请求头或传入 `0.1.0-candidate.1` 时，桌面仍返回原 `0.1.0-candidate.1` 八字段响应，既有手机零破坏。
2. **全部 6 类业务请求携带 `X-Exchange-Grant-Version` 并在数据访问与队列推进前校验**：新版手机在以下全部 6 个业务入口请求头携带本次核对取得的 `X-Exchange-Grant-Version: <grant_version>`（不修改任何冻结 0.1.0 命令／查询／回执 JSON 原字节，也不修改 GET 路径）：
   - `POST /exchange/expense-create`（消费新增）
   - `POST /exchange/receipt-lookup`（回执查询）
   - `GET /exchange/expense-snapshot`（消费快照）
   - `GET /exchange/itinerary-snapshot`（按天行程快照）
   - `POST /exchange/expense-patch/pull`（更正领取）
   - `POST /exchange/expense-patch/confirm`（更正确认）

## 2. 授权版本（`grant_version`）生成、单调性与持久化规则

- **格式**：固定匹配 `^gv-[0-9a-f]{12}-[1-9][0-9]*$`（64 字节内纯 ASCII，如 `gv-a1b2c3d4e5f6-1`）。
- **按设备严格单调递增（永不复用）**：桌面在 `pairing.sqlite` 的独立持久化表 `grant_version_state` 中按 `paired_device_id` 持久化随机 12 位十六进制 `epoch_token` 与单调递增序号 `last_grant_seq`（不随 `device_exchange_grants` 删除而级联重置）：
  - **首次授权或显式改绑**（`/control/devices/bind-exchange`）：必递增 `last_grant_seq` 生成新 `grant_version`。因此从旅行 A 改绑到 B 再改回 A（**A → B → A**）时，依次生成 `seq=1 → seq=2 → seq=3`，原 `seq=1` 永久失效。
  - **独立权限变更**（`/control/devices/snapshot-permission`、`/control/devices/itinerary-snapshot-permission`）：必递增 `last_grant_seq` 生成新 `grant_version`。
  - **撤销／重配再授权**：撤销删除授权行，重配轮换凭据并清除授权，再次授权时继续从持久化 `last_grant_seq + 1` 递增，永不回退或复用旧版本。
  - **旧配对库升级迁移**：缺少 `grant_version` 列的旧 `pairing.sqlite` 自动补列并在单事务内为已有活跃授权一次性回填稳定 `gv-<epoch>-1`，重启后保持不变。
- **不触发 `grant_version` 变更的只读／非授权操作**：
  - **单纯修改旅行名称或分支名称**（仅更新 `travel.sqlite` 的 `sessions.title` / `branches.title`）：不修改 `grant_version`，已核对的业务请求继续可用。
  - **管理页仅切换所选目标**（`/api/sync-select-target`）：不修改既有设备授权行与 `grant_version`。
  - **服务重启／管理器重开**：`grant_version` 持久化在 `pairing.sqlite`，重启前后完全一致，有效版本继续可用、已失效旧版本继续被拒。

## 3. 并发先后顺序、单实例保护与失败闭合规则

- **跨进程单实例保护（`server.lock`）**：同一配对状态目录（`state_dir`）在服务端启动前先获取非阻塞排他文件锁（POSIX `flock` / Windows `msvcrt.locking`，拒绝符号链接）。重复启动立即失败退出且不改写运行中实例的 `control.json`、`pairing.sqlite` 或监听端口；原实例正常退出或进程终止后锁自动释放，可正常重启。
- **按设备事务租约（`_DeviceExchangeGate`）**：服务端对同一 `paired_device_id` 使用与线程解耦的排他租约，将全部 7 个 `/exchange/*` 业务请求（凭据复验 → 授权与 `grant_version` 核对 → 权限校验 → 数据库事务执行）与全部授权变更操作（`bind-exchange`、`revoke`、`snapshot-permission`、`itinerary-snapshot-permission`、`pair/complete`）严格线性化：
  - **仅在业务事务实际提交或回滚后才释放租约**：业务租约在提交给异步桥接协程时移交至协程自身，由协程 `finally:` 块在 SQLite 事务实际 `COMMIT` 或 `ROLLBACK` 之后释放。即使 HTTP 处理线程等待超时返回 `504 exchange_timeout`，租约也不会提前释放，同一设备的改绑或撤权必须等待该事务真正提交或回滚后才能继续执行。
  - **控制面等待超时保护**：若改绑或撤权在等待在途业务事务时超过等待上限，失败闭合返回 `503 {"ok": false, "error": "device_exchange_busy"}` 且不修改 `pairing.sqlite`，待在途事务完成后可重试。
- **先业务后改绑／撤销**：若业务请求先进入租约，则在原授权与原 `grant_version` 下完成实际提交或回滚后，改绑／撤销才生效；绝不会在同一请求中途跨越到新旅行。
- **先改绑／撤销后业务**：若改绑／撤销先进入租约并提交，则随后进入的旧业务请求立即按下列统一优先级失败闭合，**无任何业务载荷、无账本写入、无 `exchange_outbound_operations` 状态推进（`unsent` 仍保持 `unsent`）、无 `observed_source_devices` 副作用**：

| 优先级 | 条件 | HTTP 状态 | 响应体 |
| --- | --- | --- | --- |
| 1 | 缺少或错误 Bearer / `X-Device-Id` | `401` | `{"ok": false, "error": "unauthorized"}` |
| 2 | 设备已撤销 | `403` | `{"ok": false, "error": "device_revoked"}` |
| 3 | 服务未启用隔离旅行交换（优先于版本头格式检查，覆盖全部 7 个 `/exchange/*` 入口） | `503` | `{"ok": false, "error": "exchange_not_enabled"}` |
| 4 | `GET /exchange/scope` 携带未知或重复 `X-Exchange-Scope-Version` | `400` | `{"ok": false, "error": "unsupported_scope_version"}` |
| 5 | 业务请求携带空值、非法格式或重复 `X-Exchange-Grant-Version` | `400` | `{"ok": false, "error": "invalid_grant_version"}` |
| 6 | 等待同设备在途业务事务释放租约超时 | `503` | `{"ok": false, "error": "device_exchange_busy"}` |
| 7 | 已配对但当前无有效旅行授权 | `403` | `{"ok": false, "error": "exchange_not_authorized"}` |
| 8 | 业务请求携带的 `X-Exchange-Grant-Version` 与服务端当前 `grant_version` 不一致 | `409` | `{"ok": false, "error": "grant_version_mismatch"}` |
| 9 | 业务请求 HTTP 等待在途事务超时（租约仍由在途事务持有直至提交或回滚） | `504` | `{"ok": false, "error": "exchange_timeout"}` |
| 10 | 仅限未携带 `X-Exchange-Grant-Version` 的旧版手机客户端 | 按既有原协议放行校验 | 保持与 `e2f5405` / `1cb57ff` 完全兼容 |

## 4. `0.1.0-candidate.2` 规范化摘要（`scope_sha256`）

沿用 `p1-host-intent-c14n-1` UTF-16 键排序规则，对不含 `scope_sha256` 的 9 字段 `scope` 对象（含 `grant_version`）包装为：

```json
{"canonical_profile":"p1-host-intent-c14n-1","channel":"exchange_scope","intent":{...}}
```

以无空格 UTF-8 JSON 计算 SHA-256 十六进制小写摘要作为 `scope.scope_sha256`。固定摘要见 [canonical-digests.json](./canonical-digests.json)，固定正反例见 [normative-vectors.json](./normative-vectors.json)，结果映射见 [result-mapping.json](./result-mapping.json)。

## 5. 复跑入口

```sh
# 1. 契约清单、规范化摘要、不变量与基线保护检查（含 0.1.0-candidate.1 零变更校验）
node scripts/check-contracts.mjs --baseline 3344124d43812e635df630b2f822c3b40027a5e8
node --test scripts/check-contracts.test.mjs scripts/desktop-console.test.mjs

# 2. 授权版本绑定规范向量、6 类业务端点并发/改绑/A->B->A/撤权/改名/重启/旧协议兼容回归
(cd backend && .venv/bin/pytest -vv tests/test_exchange_grant_version.py tests/test_exchange_scope.py)

# 3. 桌面管理控制台 + 参考 HTTPS 客户端双旅选旅、改绑、A->B->A 与重开管理器回归
TRAVELFLOW_SYNC_PYTHON=backend/.venv/bin/python python3 -m unittest desktop.tests.test_console desktop.tests.test_lan_pairing -v
```
