# 独立新增消费祖先合并契约候选 0.2.0-candidate.2（真实原库与 HTTPS 联验候选）

- **契约标识**：`travelflow.expense-create-candidate`
- **候选版本**：`0.2.0-candidate.2`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动联验接入）
- **权威仓库**：`TravelFlow-AI`（基线提交 `0f8771b`）
- **不可变依赖**：已冻结的 [ledger-v1](../ledger-v1/SPEC.md)（`0.1.0`）、[expense-create-v0.1.0](../expense-create-v0.1.0/SPEC.md)（`0.1.0`）、历史候选 [expense-create-v0.2.0-candidate.1](../expense-create-v0.2.0-candidate.1/SPEC.md)（`0.2.0-candidate.1`）以及全部既有候选目录保持原字节不变。

## 1. 相对 0.2.0-candidate.1 的跨端语义补充

本候选在 `0.2.0-candidate.1` 的基础上，补齐接入真实桌面原库与配对 HTTPS 所需的 5 项跨端约定：

1. **HTTPS 原文预算、规范化上限与旧路径严格隔离**：
   - **仅限候选路径（开启开关且携 `X-Exchange-Expense-Create-Version: 0.2.0-candidate.2` 的 `/exchange/expense-create` 与 `/exchange/receipt-lookup`）**：
     - 局域网 HTTPS 传输层原文上限：**`max_raw_body_bytes = 131072`**（128 KiB）；超限直接返回 HTTP `413`（`{"ok": false, "error": "payload_too_large", "max_raw_body_bytes": 131072}`），不进入业务事务。
     - 新版候选错误状态码：`unsupported_capability` 返回 HTTP `422`、`storage_busy` 返回 HTTP `503`、`unprovable_ancestor`／`entity_history_conflict`／`expense_limit_exceeded`／`outbound_patch_order_conflict` 返回 HTTP `409`。
   - **旧版路径与既有更正入口严格保持原行为**：省略版本头、`0.1.0`、未开启开关时的请求，以及 `/exchange/expense-patch/pull`、`/exchange/expense-patch/confirm` 一律保持原 **64 KiB（`65536` 字节）** 传输上限与原错误码（超限返回 `400 invalid_body`、旧版非 CNY 返回 `400 unsupported_capability`）。
   - `p1-host-intent-c14n-1` 规范化后 UTF-8 上限：**`max_canonical_bytes = 65536`**（64 KiB），与正式 `0.1.0` 逐字节一致；超限返回 HTTP `400`（`canonical_bytes`）。
   - **发送端构造边界**：移动客户端应生成紧凑 UTF-8 JSON（远小于 64 KiB），且全部标识符（含 `expected_revision_id`、`operation_id`）满足正式 `0.1.0` 边界（1..256 字符、UTF-8 ≤ 1024 字节）；候选路径同时接受合法带空白原文（≤ 128 KiB 且规范化后 ≤ 64 KiB），确保新旧版本算出同一 `intent_sha256`。
2. **同授权范围内的能力声明（`GET /exchange/scope`）**：
   - 仅当桌面显式开启联验开关（`--enable-expense-create-v020` / `enable_expense_create_v020=True`）且客户端请求 `X-Exchange-Scope-Version: 0.1.0-candidate.2` 时，`GET /exchange/scope` 在**同一只读 WAL 事务与同一授权版本（`grant_version`）**下，于顶层返回兄弟字段 `capabilities`（位于 `scope` 之外，**不改动 `scope` 结构与 `scope_sha256`**）：
     ```json
     "capabilities": {
       "expense_create_versions": ["0.1.0", "0.2.0-candidate.2"],
       "expense_create_version_header": "X-Exchange-Expense-Create-Version",
       "max_raw_body_bytes": 131072,
       "max_canonical_bytes": 65536
     }
     ```
   - 桌面未开启开关（默认）或请求 `0.1.0-candidate.1` 时，响应不携带 `capabilities`，旧客户端保持 100% 字节兼容。
3. **首次发送固定版本、冷开恢复与历史 `0.1.0` 回执不推测原则**：
   - **首次发送固定版本**：手机在首次网络投递前，依据最近核对的 `GET /exchange/scope` `capabilities.expense_create_versions` 固定该笔待发操作的 `pinned_contract_version`（支持则固定 `0.2.0-candidate.2`，否则固定 `0.1.0`），与原操作键、`expected_revision_id` 和原命令字节一并持久化；冷开或回包丢失后使用该固定版本查询回执或原字节重试，**禁止静默改写 `expected_revision_id` 或更换 `operation_id`**。
   - **能力不可用恢复**：若桌面后续关闭 `0.2.0-candidate.2`，携 `X-Exchange-Expense-Create-Version: 0.2.0-candidate.2` 的写入与查询均返回 HTTP `400` `unsupported_contract_version`；手机须保留原待发操作，并可对已发送未确认操作使用只读 `0.1.0` `receipt.lookup` 核实是否已入账（按 `intent_sha256` 严格比对）。
   - **历史 `0.1.0` 回执投影（严禁推测历史字段）**：当客户端以 `0.2.0-candidate.2` 查询或重放一笔原本由 `0.1.0` 提交的历史回执时，服务端**不得**为其猜测或补填 `merge_mode`、`base_revision_id`、`applied_onto_revision_id`，而必须返回：
     - `"receipt_format": "legacy_0.1.0"`
     - `"merge_mode": null`
     - `"base_revision_id": null`
     - `"applied_onto_revision_id": null`
     - 完整持久字段（含 `intent_sha256` 与 `result_revision_id`）。
   - 新提交的 `0.2.0-candidate.2` 回执返回 `"receipt_format": "v0.2.0"` 与完整的三版本字段；请求头省略或为 `0.1.0` 时严格返回冻结 `0.1.0` 旧回执形状。
4. **真实桌面原库 `versions` 祖先证明与旧库升级边界**：
   - 升级后所有桌面写入口（`SessionStore.create_version`、`receive_expense_create`、`save_expense_patch_with_outbox`）均写入 `versions.parent_version_id`（首版 `seq = 1` 为 `NULL`，后续为前一个头版本 `id`）。
   - 历史证明在排他 `BEGIN IMMEDIATE` 事务内核对同一 `branch_id` 的完整版本序列：
     - 必须满足严格连续、无重复的 `seq = 1..N` 并止于当前头；
     - `seq = 1` 的 `parent_version_id` 必须为 `NULL`；
     - 升级前旧库既有前缀允许 `parent_version_id IS NULL`（以连续唯一 `seq` 与完整 `plans.itinerary` 证明线性历史）；一旦分支上出现非空 `parent_version_id`，其后每一版都必须非空且严格等于 `seq - 1` 的 `id`（任何断链、成环、跨分支引用或降级缺失均失败闭合）；
     - 分叉分支的 `fork_version_id` 属于父分支而非当前分支，若提交父分支版本作为当前分支基线，返回 `unprovable_ancestor`（HTTP `409`），零写入；
     - 从 `expected_revision_id` 到当前头（含两端）每一版均须存在 `plans` 行且 `itinerary` 可解析，且 `target.entity_id` 未在当前头或任何期间版本及回执中出现（否则分别返回 `entity_exists` / `entity_history_conflict`），零写入。
5. **区分入账回执与已收桌面修订，以及未确认桌面更正与连续多笔离线新增的顺序保证**：
   - 手机须将 **`expense.create` 入账回执（`result_revision_id`）** 与 **手机已实际收到的桌面修订（`synced_desktop_revision_id`）** 严格区分：
     - 仅当回执满足 **`applied_onto_revision_id == 当前 synced_desktop_revision_id`** 时，`synced_desktop_revision_id` 才可直接推进至 `result_revision_id`；
     - 只要 **`applied_onto_revision_id != 当前 synced_desktop_revision_id`**（包括祖先追加，以及在未确认桌面更正尚未拉取前连续提交后续离线新增），手机先凭回执确认该笔新增并移出 `pending_operations`，但**保持 `synced_desktop_revision_id` 不变**，并持久记录自身追加桥接 `applied_onto_revision_id -> result_revision_id`。待全部待发新增清空后调用 `POST /exchange/expense-patch/pull`：
       - 若桌面在原基线与当前头之间存在由未确认 `expense.patch` 与**同一设备**既有 `0.2.0-candidate.2` 追加回执构成的连续可保序链（例如：**桌面先更正旧消费 `R0 -> R1` 产生未确认 `P1`，手机连续提交两笔离线新增 `E2(R0) -> R2`、`E3(R0) -> R3`**）：两笔新增各入账一次并保留 `P1(expected=R0, source=R1)` 可拉取；手机按原顺序拉取、应用并确认 `P1`（`synced` 推进至 `R1`），再沿已记录的桥接链 `R1 -> R2 -> R3` 连续推进至 `R3`，后续桌面再更正（`R3 -> R4`）亦可无缝衔接。
       - 若 `pull` 返回空队列（例如期间仅发生桌面改行程或桌面新增另一笔消费），手机即可将 `synced_desktop_revision_id` 推进至最新已确认的 `result_revision_id`。
   - **无法保证更正顺序时显式延后合并（零写入）**：若桌面存在面向该设备的未确认 `expense.patch`，但从原基线（或最早未确认更正的 `expected_revision_id`）到当前头之间插入了非更正桌面编辑（例如桌面先改行程 `R0 -> R1` 再更正旧消费 `R1 -> R2`，或 `R0 -> R1(P1) -> R2(E2)` 之后桌面又改行程到 `R3` 再来第二笔 `E3(R0)`）或存在归属不明的未确认更正，桌面在 `BEGIN IMMEDIATE` 事务内拒绝该次提交并返回 HTTP `409`：
     `{"ok": false, "error": "outbound_patch_order_conflict", "current_revision_id": "<head>", "blocking_outbound_operation_ids": [...], "contract_version": "0.2.0-candidate.2"}`，**零写入并同时保留桌面未确认更正与手机待发新增**。

## 2. 权限边界与稳定读回执查询

- **只读快照权限保持独立**：启用 `0.2.0-candidate.2` 不隐含开启 `can_read_expense_snapshot` 或 `can_read_itinerary_snapshot`；两类权限保持关闭时，祖先追加、原字节重试与反向更正拉取/确认均可正常工作。
- **稳定读与忙锁查询**：`POST /exchange/receipt-lookup` 继续在 `BEGIN IMMEDIATE` 屏障下执行；写事务进行中时无论 `0.1.0` 还是 `0.2.0-candidate.2` 均返回 `ok: true, state: "unknown", reason: "storage_busy"`。
- **与 `X-Exchange-Grant-Version` 协同**：认证、撤销与授权版本核对仍位于能力协商和业务逻辑之前。

## 3. 包内文件与桌面复跑命令

- `manifest.json`：契约元信息与 4 份包内文件 SHA-256 清单。
- `canonical-digests.json`：原命令、键重排、改字段异摘要、129 字符基线、额外空白及 `receipt.lookup` 的规范化字节与摘要（与正式 `0.1.0` 逐字节一致）。
- `normative-vectors.json`：覆盖能力发现、旧客户端兼容、原库旧表升级、分叉/缺计划/断链/成环拒绝、历史 `0.1.0` 回执不推测、能力关闭恢复、HTTPS 原文/规范化双上限、丢回包原字节重试、**桌面先更正旧消费再手机追加新消费并按序送达更正**，以及**无法保证更正顺序时 `outbound_patch_order_conflict` 延后合并并保留双方待发**。
- `result-mapping.json`：桌面真实原库与 HTTPS 入口结果映射及移动联验占位。

### 桌面复跑命令

```sh
node scripts/check-contracts.mjs --baseline 0f8771be05269ab7ab8baddec5cabd01ff554b7b
uv run --project backend pytest backend/tests/test_expense_create_v020_integration.py -v
```
