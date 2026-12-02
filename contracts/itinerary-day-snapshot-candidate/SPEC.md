# 按天读取行程只读快照契约候选（0.1.0-candidate.1）

- **契约标识**：`travelflow.itinerary-day-snapshot-candidate`
- **候选版本**：`0.1.0-candidate.1`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联合评审；冻结前不改变既有 `ledger-v1`、`expense-create-*`、`expense-patch-candidate*` 及 `expense-snapshot-candidate` 目录）
- **权威仓库**：`TravelFlow-AI`（基线提交 `29ef665`）
- **依赖基线**：`travelflow.expense-create 0.1.0`（`p1-host-intent-c14n-1` 规范化摘要规则）

## 1. 目标与边界

本候选定义桌面端在既有隔离旅行与已配对 HTTPS 服务上，向已明确获得行程读取授权的手机客户端提供**单个已授权分支的按天只读行程快照**，供后续移动侧离线展示按天活动。

- **只读不变式**：顶层固定 `"access_mode": "read_only"`，每条活动固定 `"mobile_editable": false`。快照不授予手机任何修改、新增、重排或删除行程的权限。
- **独立行程读取授权（默认关闭）**：行程快照读取由独立权限位 `can_read_itinerary_snapshot` 控制，与单笔消费写入（`can_write`）、单笔回执查询（`can_lookup_receipt`）以及消费快照读取（`can_read_expense_snapshot`）完全分离：
  - 既有／升级前的 `device_exchange_grants` 历史授权行、未显式携带 `can_read_itinerary_snapshot` 的控制面请求与旧版 `scope.json` **均默认 `can_read_itinerary_snapshot = false`**。
  - 仅拥有消费写入、回执查询或消费快照权限的设备调用 `GET /exchange/itinerary-snapshot` 必须返回 `403 unauthorized`。
  - 桌面管理页（`desktop.console`）与本地控制面（`/control/devices/bind-exchange`、`/control/devices/itinerary-snapshot-permission`）支持明确授予与单独撤销行程读取权限；单独撤销行程读取不影响原有消费同步与消费快照授权，撤销设备则立即吊销全部凭据与授权。
- **单事务一致读**：桌面在同一个 SQLite WAL 只读事务内读取目标分支的当前分支头版本（`revision_id`、`revision_seq`）及对应 `plans.itinerary`、`plans.requirements`。即使读取期间桌面发生并发行程编辑或版本推进，单次快照返回的 `revision_id`、`departure_date` 与 `days` 始终对应同一已提交快照。
- **严格作用域与分支隔离**：传输入口 `GET /exchange/itinerary-snapshot` 严格以活跃凭据绑定的 `device_exchange_grants`（`dataset_id`、`travel_id`、`branch_id`、`can_read_itinerary_snapshot`）为唯一目标，拒绝 URL 查询参数覆盖旅行或分支（返回 `404`）；其他分支数据绝不混入。

## 2. 顺序、日期、时间与地点规则

### 2.1 天序、空行程与空天

- **保留天序**：`snapshot.days` 严格保持源数据 `plans.itinerary.days` 的原始数组顺序；`day` 为 `1..60` 的精确正整数且不得重复（重复 `day` 失败关闭返回 `invalid_target_state`）。
- **空行程**：`plans.itinerary` 为 `null` 或 `days` 为 `[]` 时返回 `days: []`、`summary.day_count: 0`、`coverage.status: "complete"`。
- **空天**：某天 `activities` 为 `[]` 时必须原位保留该天（`activity_count: 0`、`activities: []`），并计入 `summary.empty_day_count`。
- **日期规则（不编造未知日期）**：仅当源数据 `plans.requirements.departure_date` 有合法 `YYYY-MM-DD` 日期时，输出 `snapshot.departure_date` 及每天对应的 `day.date = departure_date + (day - 1) 天`；当 `departure_date` 为 `null` 或缺省时，`snapshot.departure_date` 与所有 `day.date` 均为 `null`。

### 2.2 活动顺序、已有时间与地点（缺失时间不推算）

- **保留活动顺序**：每天的 `activities` 严格保持源数据数组顺序，严禁按 `start_time` 或 `id` 重排。
- **缺失时间留空且不推算**：
  - `start_time` 仅透传源数据已有的 `HH:MM`（`00:00..23:59`）；源数据缺失或为 `null` 时必须保持 `null`，严禁依据上一项时间、耗时或交通腿推算。
  - `duration_minutes` 仅透传源数据已有的 `0..1440` 精确整数；缺失时保持 `null`。
  - `start_day_offset` 透传源数据 `0..60` 精确整数（缺省 `0`）；`time_is_suggested` 透传布尔标记（缺省 `true`）。
- **已有地点与规划起点**：
  - 透传稳定 `id`、活动名称 `title`、类别 `kind`（`attraction | station | hotel | meal | free_time | transport | other`）、规划起点标记 `is_planning_origin`、`place_name`、`city`、`address_hint`、`place_status`、`notes`。
  - 当源数据已匹配 `place` 对象时，透传无浮点字符串摘要 `place: { id, name, address, city, district }`（经纬度与照片引用不进入首版离线只读子集，分别在 `unsupported_fields` 记为 `place.coordinates`、`place.photos`），保证跨语言规范化 JSON 与摘要零浮点漂移。
- **JS 安全整数边界**：所有输出整数（`revision_seq`、`day`、`start_day_offset`、`duration_minutes`、`activity_count` 与 `summary.*`）均受 `[-9007199254740991, 9007199254740991]` 约束，越界失败关闭返回 `invalid_target_state`。

### 2.3 覆盖边界说明

| `coverage.status` | 触发条件 | 行为 |
| --- | --- | --- |
| `complete` | 全部天与活动均在首版显示子集内且无非空扩展字段被省略 | `is_complete_day_set: true`，`is_complete_activity_set: true`，`warnings: []` |
| `partial_fields` | 全部有效活动已纳入，但存在被省略的非默认扩展字段（如天级 `legs`/`warnings`/`schedule_notes`、活动级 `booking`/`cost`/`progress`/`place.coordinates`） | `omitted_day_fields`、`omitted_activity_fields` 与 `warnings` 逐项列明 |
| `partial_activities` | 存在结构非法或重复 `id` 的活动记录被排除 | 排除项列于 `coverage.excluded_activities`，`is_complete_activity_set: false`，`warnings` 含 `excluded_activities_present` |

## 3. 规范化摘要（`snapshot_sha256`）

沿用 `p1-host-intent-c14n-1` UTF-16 键排序规则，对不含 `snapshot_sha256` 的 `snapshot` 对象包装为：

```json
{"canonical_profile":"p1-host-intent-c14n-1","channel":"itinerary_snapshot","intent":{...}}
```

以无空格 UTF-8 JSON 编码计算 SHA-256 十六进制小写摘要，作为 `snapshot.snapshot_sha256`。固定向量摘要见 [canonical-digests.json](./canonical-digests.json)。

## 4. 复跑入口

```sh
# 1. 契约清单、规范化摘要、只读不变量与基线保护检查
node scripts/check-contracts.mjs --baseline 29ef665449ea0ce17909017bb2c08fc44d35d86a
node --test scripts/check-contracts.test.mjs scripts/desktop-console.test.mjs

# 2. 按天行程快照规范向量、一致读并发修改、配对 HTTPS 独立授权/撤权/跨分支隔离回归
(cd backend && .venv/bin/pytest -v tests/test_itinerary_snapshot.py)

# 3. 桌面管理页独立行程读取授权授予/撤销与旧库迁移验证
python -m unittest desktop.tests.test_console desktop.tests.test_lan_pairing -v

# 4. 隔离 CLI 按天行程快照入口（需显式 --allow-itinerary-snapshot 开启）
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py init-trip --work-dir <work-dir> --allow-itinerary-snapshot
backend/.venv/bin/python backend/scripts/exchange_trip_handoff.py itinerary-snapshot \
  --database <work-dir>/travel.sqlite \
  --scope <work-dir>/scope.json \
  --travel-id 92ba6a148a17 \
  --branch-id f4f921d01f4e \
  --source-device-id mobile-handoff-device-1
```
