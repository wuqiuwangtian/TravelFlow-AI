# 首次授权消费账本只读快照契约候选（0.1.0-candidate.1）

- **契约标识**：`travelflow.expense-snapshot-candidate`
- **候选版本**：`0.1.0-candidate.1`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联合评审；冻结前不改变既有 `ledger-v1`、`expense-create-v0.1.0` 及 `expense-patch-candidate*` 目录）
- **权威仓库**：`TravelFlow-AI`（基线提交 `0054852`）
- **依赖基线**：`travelflow.ledger-projection 0.1.0`（账目整分汇总规则）、`travelflow.expense-create 0.1.0`（`p1-host-intent-c14n-1` 规范化摘要规则与操作键）

## 1. 目标与边界

本候选定义桌面端在既有隔离旅行与已配对 HTTPS 服务上，向已明确获得整分支只读快照授权的手机客户端提供**单个已授权分支的只读消费快照**。

- **只读不变式**：顶层固定 `"access_mode": "read_only"`，每条消费固定 `"mobile_editable": false`。无论消费由桌面本地记账（`desktop_local`）、请求方手机自身此前同步（`mobile_self`）还是其他手机同步（`mobile_other`）产生，快照均不授予手机修改或删除权限。
- **独立快照读取授权（默认关闭）**：整分支消费快照读取由独立权限位 `can_read_expense_snapshot` 控制，与单笔写入（`can_write`）和单笔回执查询（`can_lookup_receipt`）分离：
  - 既有／升级前的 `device_exchange_grants` 历史授权行、未显式携带 `can_read_expense_snapshot` 的控制面请求与旧版 `scope.json` **均默认 `can_read_expense_snapshot = false`**，不会因原有单笔同步授权而静默开放整分支快照读取。
  - 桌面管理页（`desktop.console`）与本地控制面（`/control/devices/bind-exchange`、`/control/devices/snapshot-permission`）支持对已配对设备明确授予或单独撤销整分支只读快照权限；单独撤销快照读取不影响原有单笔 `expense.create`／`receipt.lookup` 授权，撤销设备则立即吊销全部凭据与授权。
- **单事务一致读**：桌面在同一个 SQLite WAL 只读事务内读取目标分支的当前分支头版本（`revision_id`、`revision_seq`）、对应 `plans.itinerary` 消费记录及各消费诞生版本对应的接收回执。即使读取期间发生并发写入，单次快照返回的 `revision_id`、消费列表与 `ledger_summary` 始终对应同一已提交快照。
- **严格作用域与分支隔离**：传输入口 `GET /exchange/expense-snapshot` 严格以活跃凭据绑定的 `device_exchange_grants`（`dataset_id`、`travel_id`、`branch_id`、`source_device_id`、`can_read_expense_snapshot`）为唯一目标，不接受 URL 查询参数覆盖旅行或分支；未配对返回 `401 unauthorized`，已配对未授权旅行返回 `403 exchange_not_authorized`，已授权旅行但未授予快照读取权限返回 `403 unauthorized`，已撤销设备返回 `403 device_revoked`。

## 2. 首版支持字段与来源标识

### 2.1 首版支持显示的消费字段

每条纳入快照的消费包含以下稳定字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `string` | 稳定消费 ID（与桌面 `plans.itinerary.expenses[*].id` 一致） |
| `title` | `string` | 消费标题（1–100 字符，非纯空白） |
| `amount_cents` | `integer` | 精确正整分数（`1..9999999999`，不接受浮点或布尔） |
| `currency` | `"CNY"` | 币种；桌面旧模型缺省时视为 `"CNY"`，显式非 `"CNY"` 计入排除清单 |
| `paid_on` | `string \| null` | 付款日期（缺省为 `null`） |
| `category` | `string` | 消费类别（`transport \| lodging \| meal \| ticket \| shopping \| other`） |
| `notes` | `string` | 备注（缺省为空串 `""`） |
| `created_at` | `string \| null` | 创建时间文本 |
| `updated_at` | `string \| null` | 更新时间文本 |
| `origin` | `object` | `source_kind` 为 `desktop_local` / `mobile_self` / `mobile_other`；仅 `mobile_self` 附带 `origin_operation`（`dataset_id`、`source_device_id`、`operation_id`），其余为 `null`，避免泄露其他设备操作键 |
| `mobile_editable` | `false` | 恒为 `false`，明确禁止手机基于快照获得编辑权限 |
| `unsupported_fields` | `string[]` | 该条消费上未纳入首版显示子集的非空扩展字段名（字典序） |

### 2.2 混合币种退款／报销口径、JS 安全整数边界与覆盖边界

桌面复用 `contracts/ledger-v1` 的八项整分汇总规则，并补充以下严格边界：

1. **禁止将外币或币种未明的退款／报销计为人民币**：
   - 回款记录若显式声明 `currency`：仅当 `currency == "CNY"` 且未指向已排除的非 CNY／非法消费时才纳入 CNY 汇总；显式非 CNY 币种记为 `unsupported_currency`，`null`／空串／`"unknown"`／非字符串记为 `unknown_currency`，指向非 CNY 消费的 `"CNY"` 回款记为 `currency_mismatch`。
   - 回款记录若省略 `currency`（桌面旧 `ExpenseAdjustment` 结构）：指向已纳入 CNY 消费则继承为 CNY；指向已排除的外币消费则继承其外币并排除为 `unsupported_currency`；指向已排除非法消费则排除为 `unknown_currency`；在存在外币／排除消费或非 CNY／未知币种回款的混合币种分支中，无法匹配现存消费的孤立回款因币种未明，一律排除为 `unknown_currency`（仅在纯 CNY 无排除信号的旧分支中沿用 `ledger-v1` 孤立回款规则）。
   - 多条消费共用同一 ID 时，关联回款的父记录有歧义。省略币种的回款按 `unknown_currency` 排除。
   - 被排除的回款统一列于 `coverage.excluded_adjustments`（计入 `ledger_summary.excluded_adjustment_count`，且 `coverage.warnings` 包含 `excluded_adjustments_present`）。一旦存在任何被排除回款（`excluded_adjustment_count > 0`），`refunded_cents`、`reimbursed_cents`、`pending_refund_cents`、`pending_reimbursement_cents`、`net_expense_cents`、`net_outlay_cents`、`over_recovered_cents` 全部置为 `null` 且 `is_complete_trip_total = false`，绝不将部分或混合币种回款伪装为完整人民币汇总。
2. **所有输出整数的 JS 安全整数边界（`[-9007199254740991, 9007199254740991]`）**：
   - 所有输入金额、累加中间值以及最终输出金额（含 `amount_cents`、`included_cny_paid_cents`、`paid_cents`、`refunded_cents`、`reimbursed_cents`、`pending_refund_cents`、`pending_reimbursement_cents`、`over_recovered_cents`、**以及可为负值的 `net_expense_cents` 与 `net_outlay_cents`** 和 `revision_seq`）均须落在 JS 安全整数闭区间 `[-(2^53 - 1), +(2^53 - 1)]` 内。
   - 任意字段（包括最终净支出 `net_expense_cents` 或最终净实付 `net_outlay_cents` 负向下溢）超出该区间时，必须失败关闭并返回 `{"ok": false, "error": "invalid_target_state"}`（HTTP `409`），绝不截断、回绕或静默舍入。
3. **覆盖状态矩阵（避免部分金额冒充完整总额）**：

| `coverage.status` | 触发条件 | `ledger_summary` 行为 |
| --- | --- | --- |
| `complete` | 全部消费为有效 CNY、无被省略非空字段、无回款调整 | 八项整分汇总全部为精确安全整数，`is_complete_trip_total: true`，`is_complete_expense_set: true`，`is_complete_adjustment_set: true`，`is_complete_trip_ledger: true` |
| `partial_fields` | 全部消费为有效 CNY、无回款调整，但存在被省略的非空字段（如 `receipt_ids`、`day`、`activity_id`、`budget_item_id`、`settles_budget` 或未知字段） | 金额仍为完整消费总额（`is_complete_trip_total: true`），`omitted_expense_fields` 与 `warnings` 逐项列明省略字段 |
| `partial_ledger` | 全部消费为有效 CNY，但分支存在退款／报销 `adjustments`（明细未包含在消费快照中） | 若 `excluded_adjustment_count == 0`，按 `ledger-v1` 输出八项整分汇总（`is_complete_trip_total: true`）；若存在外币或币种未明回款（`excluded_adjustment_count > 0`），`paid_cents` 保持完整消费实付，而全部回款与净额字段置为 `null`、`is_complete_trip_total: false`、`warnings` 含 `excluded_adjustments_present` 与 `adjustments_not_included` |
| `partial_expenses` | 存在非 CNY 币种（`unsupported_currency`）或非法消费记录（`invalid_expense_record`）被排除出首版消费列表 | **`paid_cents`、`net_expense_cents`、`net_outlay_cents`、`over_recovered_cents` 置为 `null`**，`is_complete_trip_total: false`，`is_complete_expense_set: false`，仅在 `included_cny_paid_cents` 给出已纳入人民币子集小计；若同时存在外币／币种未明回款，四个回款汇总字段亦全部置为 `null` |

## 3. 规范化摘要（`snapshot_sha256`）

沿用 `p1-host-intent-c14n-1` UTF-16 键排序规则，对不含 `snapshot_sha256` 的 `snapshot` 对象包装为：

```json
{"canonical_profile":"p1-host-intent-c14n-1","channel":"snapshot","intent":{...}}
```

以无空格 UTF-8 JSON 编码计算 SHA-256 十六进制小写摘要，作为 `snapshot.snapshot_sha256`。固定向量摘要见 [canonical-digests.json](./canonical-digests.json)。

## 4. 移动侧下一阶段接入要点

- 新绑定首次授权且桌面已明确开启 `can_read_expense_snapshot` 后，调用 `GET /exchange/expense-snapshot` 获取只读消费快照并落盘，断网冷启动可展示；若收到 `403 unauthorized`（旧授权默认关闭或快照读取已单独撤销），提示在桌面管理页开启快照读取授权，并保留手机本地既有账目与单笔同步能力。
- 依据 `origin.source_kind == "mobile_self"` 时的 `origin.origin_operation` 与稳定消费 `id` 核对手机本地已确认记录；导入桌面已有消费**严禁**生成新的待发送 `expense.create` 命令。
- 当 `ledger_summary.is_complete_trip_total == false` 或 `coverage.is_complete_trip_ledger == false` 时，界面须展示覆盖边界提示，不得将 `included_cny_paid_cents` 或 `null` 回款／净额冒充整趟完整总额。

## 5. 复跑入口

```sh
# 1. 契约清单、规范化摘要、安全整数不变量与基线保护检查
node scripts/check-contracts.mjs --baseline 0054852ef485108918c8e55ead38d0fafa78a68f
node --test scripts/check-contracts.test.mjs scripts/desktop-console.test.mjs

# 2. 消费快照规范向量、混合币种回款、JS 安全整数边界、一致读并发写入、配对 HTTPS 独立授权/撤权/跨分支隔离回归
(cd backend && .venv/bin/pytest -v tests/test_exchange_snapshot.py)

# 3. 桌面管理页独立快照授权授予/撤销与旧库迁移验证
python -m unittest desktop.tests.test_console desktop.tests.test_lan_pairing -v

# 4. 隔离 CLI 只读快照入口（需显式 --allow-expense-snapshot 开启）
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py init-trip --work-dir <work-dir> --allow-expense-snapshot
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py expense-snapshot \
  --database <work-dir>/travel.sqlite \
  --scope <work-dir>/scope.json \
  --travel-id 92ba6a148a17 \
  --branch-id f4f921d01f4e \
  --source-device-id mobile-handoff-device-1
```
