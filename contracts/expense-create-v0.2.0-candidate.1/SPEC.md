# 独立新增消费祖先合并契约候选 0.2.0-candidate.1（评审候选）

- **契约标识**：`travelflow.expense-create-candidate`
- **候选版本**：`0.2.0-candidate.1`
- **状态**：`candidate`（`shared_contract_version: null`，供桌面与移动两端联合评审）
- **权威仓库**：`TravelFlow-AI`（基线提交 `132957e`）
- **不可变依赖**：已冻结的 [ledger-v1](../ledger-v1/SPEC.md)（`0.1.0`）、[expense-create-v0.1.0](../expense-create-v0.1.0/SPEC.md)（`0.1.0`）及全部既有候选目录均保持原字节不变。

## 1. 范围与非目标

本候选只解决**离线单笔无关联人民币消费新增（`expense.create`）在桌面先行推进同一分支后的安全追加合并**：

- **保留原命令与原意图**：手机端继续发送与 `travelflow.expense-create 0.1.0` 字节完全一致的控制信封（`profile = "p1-host-control-1"`、`kind = "expense.create"`）与查询信封（`profile = "p1-host-query-1"`、`kind = "receipt.lookup"`），沿用正式 `0.1.0` 解析器与 `p1-host-intent-c14n-1` 规范化规则：标识符长度 1..256 字符且 UTF-8 ≤ 1024 字节（含 `expected_revision_id`），65536 字节上限只作用于**规范化后 UTF-8 字节**（不因原文额外空白误拒），确保同一合法命令在 `0.1.0` 与 `0.2.0-candidate.1` 两端产生完全一致的规范化字节与 `intent_sha256`。
- **重试不变原则**：手机在断线、回包丢失或迟到重放时，**必须保留原始 `operation` 键、原始 `expected_revision_id` 与完整原始意图字节**，不得改写基线或更换 `operation_id`。
- **只读快照权限继续独立**：选用 `0.2.0-candidate.1` **不隐含授予** `can_read_expense_snapshot` 或 `can_read_itinerary_snapshot`；桌面在权威原库内自行证明共同祖先与实体无冲突，因此即使手机默认未开启两类只读快照权限，也可完成独立新增消费的安全合并。
- **明确非目标（另行推进）**：同笔消费金额分歧裁决、桌面新增消费主动下发、消费删除/恢复、非金额字段编辑、含日程/活动/预算/票据关联（`day`/`activity_id`/`budget_item_id`/`receipt_ids` 非空）消费的跨端合并、以及正式应用主路径接入（须先通过两端候选评审）。

## 2. 新旧客户端契约版本选择规则

两端通过业务请求头 **`X-Exchange-Expense-Create-Version`** 显式选择契约版本，不改动冻结 `0.1.0` 命令/查询 JSON 字节，也不破坏任何既有客户端：

| 客户端类型 | 请求头 `X-Exchange-Expense-Create-Version` | 服务端行为 |
| :--- | :--- | :--- |
| **旧版客户端（默认兼容）** | 省略该请求头，或显式传入 `0.1.0` | **严格沿用已冻结 `0.1.0` 语义**：仅当 `expected_revision_id == current_head` 时提交；分支头已前进时一律返回 `baseline_conflict`（不自动做祖先合并），响应 `contract_version = "0.1.0"` 且回执保持旧字段集合 |
| **新版客户端（候选）** | 显式传入单一值 `0.2.0-candidate.1` | 启用本候选的祖先证明与独立追加规则，响应 `contract_version = "0.2.0-candidate.1"`，回执区分三版本字段与 `merge_mode` |
| **未知／畸形／重复版本头** | 空字符串、未知版本号（如 `9.9.9`）或重复多个头 | 立即失败闭合，返回 `unsupported_contract_version`（HTTP `400`），**零写入、不泄露回执或分支状态** |

- **能力发现（未来接入阶段）**：正式集成时由桌面只读能力／作用域协商声明支持的 `expense.create` 版本列表（如 `["0.1.0", "0.2.0-candidate.1"]`）；未确认对端支持 `0.2.0-candidate.1` 的客户端继续默认按 `0.1.0` 交互。
- **与 `X-Exchange-Grant-Version` 协同**：版本选择头与 `exchange-scope-candidate.2` 的 `X-Exchange-Grant-Version` 正交，鉴权与授权版本核对仍位于业务逻辑与回执读取之前。

## 3. 祖先证明与安全追加条件（必须全部成立）

桌面接收 `0.2.0-candidate.1` 的 `expense.create` 请求时，在单次排他写事务（`BEGIN IMMEDIATE`）内按以下严格顺序执行：

1. **鉴权、授权作用域与非归档检查**：先核对调用设备身份、`can_write`、`dataset_id` 及显式授权的 `(travel_id, branch_id)`，确认目标旅行未归档且分支存在；失败返 `unauthorized`，零写入且不泄露回执。
2. **先查持久回执（幂等与同键冲突保护）**：按 `(dataset_id, source_device_id, operation_id)` 查询持久回执：
   - 命中且完整规范化意图（含原始 `expected_revision_id`、目标、金额、`allow_shared_receipts` 等全部字段）完全一致：直接返回原回执（`replayed: true`、`merge_mode`、`base_revision_id`、`applied_onto_revision_id`、`result_revision_id`），**即使分支头随后继续推进或消费已达 2000 笔上限**，零新增写入。
   - 命中但规范化意图不同（如改金额或翻转布尔字段）：返回 `intent_conflict`，零写入。
3. **无关联 CNY 消费能力与字段校验**：沿用 `0.1.0` 字段约束，要求 `currency == "CNY"`、`paid_on == null`、`day == null`、`activity_id == null`、`receipt_ids == []`、`budget_item_id == null`、`settles_budget == false`、`1 <= amount_cents <= 9999999999`；任一越界外键关联或非 CNY 返回 `unsupported_capability`（畸形类型/范围返回 `invalid_field`／`type`／`integer_range`），零写入。
4. **同分支有效祖先证明**：
   - 桌面必须从 `current_head` 沿**同一 `(dataset_id, travel_id, branch_id)`** 的权威父版本链（`parent_revision_id`）**完整回溯至根节点（`parent_revision_id IS NULL`）**，先证明整个分支主链无断层、无环、不跨旅行、不跨分支，再确认 `expected_revision_id` 位于该已证明无环主链上：
     - 若 `expected_revision_id == current_head`：`merge_mode = "fast_forward"`，期间修订列表为空。
     - 若 `expected_revision_id != current_head` 且位于无环主链上：`merge_mode = "ancestor_append"`，收集两者之间的全部期间修订。
   - 若 `expected_revision_id` 不存在、仅存在于其他分支/旅行、位于已分叉/回滚的旁枝、父链中间断层、或分支历史任意位置成环（**包括 `expected_revision_id` 位于环内**，如 `rev-001 ↔ rev-002` 中以 `rev-001` 或 `rev-002` 作为基线）：一律返回 `unprovable_ancestor`（携带当前 `current_revision_id`），**零写入**（分支头、版本链、账本与回执表均保持原状）。
5. **实体唯一性与期间历史保护**：
   - 若 `target.entity_id` 已存在于 `current_head`：返回 `entity_exists`，**零写入**。
   - 若 `target.entity_id` 曾出现在 `expected_revision_id`、或在其与 `current_head` 之间的任何修订中**被创建或删除**（即使在 `current_head` 已被删掉）：返回 `entity_history_conflict`，**零写入**。
6. **现有业务约束校验**：`current_head` 已有消费笔数必须 `< 2000`（否则返 `expense_limit_exceeded`，零写入）。
7. **单事务原子提交**：基于 `current_head` 完整保留桌面期间全部行程修改与其他消费，仅追加该笔新消费，生成 `result_revision_id`（`parent_revision_id = current_head`），并在同一事务内写入持久回执。并发重复投递由排他写锁线性化，先提交者返 `replayed: false`，后到者命中步骤 2 返同一回执且 `replayed: true`，全局只入账一次。

## 4. 三版本回执与稳定读查询语义（`0.2.0-candidate.1`）

`0.2.0-candidate.1` 的提交回执与 `receipt.lookup` 回执在既有字段基础上显式区分三个版本锚点与合并模式：

| 字段 | 含义 |
| :--- | :--- |
| `base_revision_id` | 手机原命令声明的 `expected_revision_id`（共同起点，如 `R0`） |
| `applied_onto_revision_id` | 桌面实际追加所基于的提交前头版本（如桌面已改行程到 `R1`，此处为 `R1`；无并发改动时等于 `R0`） |
| `result_revision_id` | 追加成功后生成的新分支头版本（如 `R2`） |
| `merge_mode` | `"fast_forward"`（`base_revision_id == applied_onto_revision_id`）或 `"ancestor_append"`（`base_revision_id != applied_onto_revision_id`） |
| `intent_sha256` | 对原始命令封装对象的 `p1-host-intent-c14n-1` SHA-256 摘要，供丢包后核验确认 |

- **写事务进行中的回执查询（继承冻结 `0.1.0` 稳定读语义）**：`receipt.lookup` 在报告 `not_found_at_settled_read` 之前必须先在 SQLite 上获取一次稳定读屏障（`BEGIN IMMEDIATE` 后即回滚）。若另一连接正持有写事务锁，无论请求版本为 `0.1.0`（含省略头）还是 `0.2.0-candidate.1`，都必须返回 `ok: true, state: "unknown", reason: "storage_busy"`，绝不可过早报告 `not_found_at_settled_read`；待写事务提交后再次查询返回 `committed`，回滚后再次查询返回 `not_found_at_settled_read`。

## 5. 包内文件与桌面参考复跑命令

- `manifest.json`：契约元信息与 4 份包内文件 SHA-256 清单（禁止符号链接与未登记文件）。
- `canonical-digests.json`：原命令、键重排、改金额／改基线／改共享标志异摘要、129 字符版本 ID、额外空白与规范化等价及 `receipt.lookup`（含 256 字符 `operation_id`）的规范化字节、十六进制与 SHA-256，与正式 `0.1.0` 解析器逐字节一致。
- `normative-vectors.json`：15 组场景（覆盖直进提交、桌面改行程后追加、桌面新增另一笔消费后追加、回包丢失与继续编辑后迟到重放、同键异意图、错误分支/错误旅行、不可证明祖先/断链/旁枝、实体已存在与期间先建后删、2000 笔上限边界、带外键关联越界、新旧客户端版本协商与不支持版本拒绝、双线程并发重复提交、环内基线成环历史零写入、写事务持锁期间 `unknown / storage_busy` 及提交／回滚后查询、以及 129 字符版本 ID 与超长空白原文兼容）。
- `result-mapping.json`：桌面参考实现结果映射与移动评审占位。

### 桌面复跑命令

```sh
node scripts/check-contracts.mjs --baseline 132957e3b5fea88e995435f72c2eee4b08d9f623
python3 -m desktop.expense_create_v020_candidate --contract-bundle contracts/expense-create-v0.2.0-candidate.1
python3 -m unittest desktop.tests.test_expense_create_v020_candidate -v
```
