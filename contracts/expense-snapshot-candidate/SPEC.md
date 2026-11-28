# 首次授权消费账本只读快照契约候选（0.1.0-candidate.1）

- **契约标识**：`travelflow.expense-snapshot-candidate`
- **候选版本**：`0.1.0-candidate.1`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联合评审；冻结前不改变既有 `ledger-v1`、`expense-create-v0.1.0` 及 `expense-patch-candidate*` 目录）
- **权威仓库**：`TravelFlow-AI`（基线提交 `0054852`）
- **依赖基线**：`travelflow.ledger-projection 0.1.0`（账目整分汇总规则）、`travelflow.expense-create 0.1.0`（`p1-host-intent-c14n-1` 规范化摘要规则与操作键）

## 1. 目标与边界

本候选定义桌面端在既有隔离旅行与已配对 HTTPS 服务上，向已获旅行授权的手机客户端提供**单个已授权分支的只读消费快照**。

- **只读不变式**：顶层固定 `"access_mode": "read_only"`，每条消费固定 `"mobile_editable": false`。无论消费由桌面本地记账（`desktop_local`）、请求方手机自身此前同步（`mobile_self`）还是其他手机同步（`mobile_other`）产生，快照均不授予手机修改或删除权限。
- **单事务一致读**：桌面在同一个 SQLite WAL 只读事务内读取目标分支的当前分支头版本（`revision_id`、`revision_seq`）、对应 `plans.itinerary` 消费记录及各消费诞生版本对应的接收回执。即使读取期间发生并发写入，单次快照返回的 `revision_id`、消费列表与 `ledger_summary` 始终对应同一已提交快照。
- **严格作用域与分支隔离**：传输入口 `GET /exchange/expense-snapshot` 严格以活跃凭据绑定的 `device_exchange_grants`（`dataset_id`、`travel_id`、`branch_id`、`source_device_id`）为唯一目标，不接受 URL 查询参数覆盖旅行或分支；未配对返回 `401 unauthorized`，已配对未授权旅行返回 `403 exchange_not_authorized`，缺少读取权限返回 `403 unauthorized`，已撤销返回 `403 device_revoked`。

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
| `category` | `string` | 消费类别（`transport \| hotel \| food \| ticket \| shopping \| other`） |
| `notes` | `string` | 备注（缺省为空串 `""`） |
| `created_at` | `string \| null` | 创建时间文本 |
| `updated_at` | `string \| null` | 更新时间文本 |
| `origin` | `object` | `source_kind` 为 `desktop_local` / `mobile_self` / `mobile_other`；仅 `mobile_self` 附带 `origin_operation`（`dataset_id`、`source_device_id`、`operation_id`），其余为 `null`，避免泄露其他设备操作键 |
| `mobile_editable` | `false` | 恒为 `false`，明确禁止手机基于快照获得编辑权限 |
| `unsupported_fields` | `string[]` | 该条消费上未纳入首版显示子集的非空扩展字段名（字典序） |

### 2.2 账目汇总与覆盖边界（避免部分金额冒充完整总额）

桌面复用 `contracts/ledger-v1` 的八项整分汇总规则（受 JS `Number.MAX_SAFE_INTEGER` 约束）并显式输出 `coverage`：

| `coverage.status` | 触发条件 | `ledger_summary` 行为 |
| --- | --- | --- |
| `complete` | 全部消费为有效 CNY、无被省略非空字段、无回款调整 | `paid_cents` / `net_expense_cents` / `net_outlay_cents` 为精确整分，`is_complete_trip_total: true`，`is_complete_expense_set: true`，`is_complete_trip_ledger: true` |
| `partial_fields` | 全部消费为有效 CNY、无回款调整，但存在被省略的非空字段（如 `receipt_ids`、`day`、`activity_id`、`budget_item_id`、`settles_budget` 或未知字段） | 金额仍为完整消费总额（`is_complete_trip_total: true`），`omitted_expense_fields` 与 `warnings` 逐项列明省略字段 |
| `partial_ledger` | 全部消费为有效 CNY，但分支存在退款／报销 `adjustments`（明细未包含在消费快照中） | 仍按 `ledger-v1` 计算八项整分汇总，同时标记 `has_adjustments: true`、`adjustments_included: false`、`is_complete_trip_ledger: false`、`warnings` 含 `adjustments_not_included` |
| `partial_expenses` | 存在非 CNY 币种（`unsupported_currency`）或非法消费记录（`invalid_expense_record`）被排除出首版消费列表 | **`paid_cents`、`net_expense_cents`、`net_outlay_cents`、`over_recovered_cents` 全部置为 `null`**，`is_complete_trip_total: false`，`is_complete_expense_set: false`，仅在 `included_cny_paid_cents` 给出已纳入人民币子集小计，并在 `coverage.excluded_expenses` 显式列出被排除项及原因 |

## 3. 规范化摘要（`snapshot_sha256`）

沿用 `p1-host-intent-c14n-1` UTF-16 键排序规则，对不含 `snapshot_sha256` 的 `snapshot` 对象包装为：

```json
{"canonical_profile":"p1-host-intent-c14n-1","channel":"snapshot","intent":{...}}
```

以无空格 UTF-8 JSON 编码计算 SHA-256 十六进制小写摘要，作为 `snapshot.snapshot_sha256`。固定向量摘要见 [canonical-digests.json](./canonical-digests.json)。

## 4. 移动侧下一阶段接入要点

- 新绑定首次授权后调用 `GET /exchange/expense-snapshot` 获取只读消费快照并落盘，断网冷启动可展示。
- 依据 `origin.source_kind == "mobile_self"` 时的 `origin.origin_operation` 与稳定消费 `id` 核对手机本地已确认记录；导入桌面已有消费**严禁**生成新的待发送 `expense.create` 命令。
- 当 `ledger_summary.is_complete_trip_total == false` 或 `coverage.is_complete_trip_ledger == false` 时，界面须展示覆盖边界提示，不得将 `included_cny_paid_cents` 冒充整趟完整总额。

## 5. 复跑入口

```sh
# 1. 契约清单、规范化摘要与基线保护检查
node scripts/check-contracts.mjs --baseline 0054852ef485108918c8e55ead38d0fafa78a68f

# 2. 消费快照规范向量、一致读并发写入、配对 HTTPS 鉴权/撤权/跨分支隔离回归
(cd backend && .venv/bin/pytest -v tests/test_exchange_snapshot.py)

# 3. 隔离 CLI 只读快照入口
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py expense-snapshot \
  --database <work-dir>/travel.sqlite \
  --scope <work-dir>/scope.json \
  --travel-id 92ba6a148a17 \
  --branch-id f4f921d01f4e \
  --source-device-id mobile-handoff-device-1
```
