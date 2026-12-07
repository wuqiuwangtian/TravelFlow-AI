# 双端离线并发编辑与安全合并评估（路线图第 14 项）

- **评估日期**：2026-12-07
- **代码基线**：桌面 `main` `317a5f5`（分支 `antigravity/offline-merge-evaluation`）
- **评估原则**：只做现状验证、可复跑用例与差距评估；**未修改**任何既有生产同步规则与 `contracts/` 已发布契约。
- **测试边界**：全程使用临时虚构正常应用 SQLite 数据库（`虚构苏州三日游` 含主分支与非主分叉分支 `虚构园林备选`，另有 `虚构南京两日游` 作为隔离哨兵），通过真实 FastAPI 路由、已验收的 `enable_source_sync()` 与 `desktop.lan_pairing` HTTPS 服务执行；不触碰个人数据库或 `.env`。

## 1. 复跑命令

```sh
# 1. 离线并发三场景 + 双投递顺序 + 重试 + 缺失入口与契约样例评估（4 项）
(cd backend && .venv/bin/pytest -vv tests/test_offline_merge_evaluation.py)

# 2. 核对已发布契约未被修改（相对基线 317a5f5）
node scripts/check-contracts.mjs --baseline 317a5f59e5619a675280c4568d31ae6fdad6021f

# 3. 核对现有 expense-patch 候选参考实现与文档链接
python3 -m unittest desktop.tests.test_expense_patch_candidate -v
node scripts/check-docs-links.mjs
```

可复跑测试源码：[test_offline_merge_evaluation.py](../../../backend/tests/test_offline_merge_evaluation.py)。

---

## 2. 真实操作入口盘点（已有 vs 缺失）

| 操作方向与业务动作 | 当前是否存在真实入口 | 入口位置 / 缺失说明 |
| :--- | :---: | :--- |
| 桌面调整行程活动 | **有** | `PUT /api/versions/{version_id}/days/{number}/activities/{activity_id}`（[routes_itinerary.py](../../../backend/app/api/routes_itinerary.py)） |
| 桌面新增消费 | **有（单向本地）** | `POST /api/versions/{version_id}/expenses`（仅提交桌面新版本，**不写** `exchange_outbound_operations`，无桌面→手机新增推送） |
| 桌面修改手机原创消费金额（仅改金额） | **有** | `PUT /api/versions/{version_id}/expenses/{expense_id}` → `save_expense_patch_with_outbox()` 入队 `expense.patch`（[exchange_outbox.py](../../../backend/app/services/exchange_outbox.py)） |
| 桌面修改桌面原创消费 / 或修改非金额字段 | **仅本地，无同步队列** | `PUT /api/versions/{version_id}/expenses/{expense_id}` 写入桌面新版本，但 `find_received_expense_origin()` 为 `None` 或 `is_amount_only_expense_edit()` 为 `False`，**不生成**出站更正 |
| 手机新增消费 → 桌面 | **有** | `POST /exchange/expense-create`（`travelflow.expense-create 0.1.0`，[exchange_receive.py](../../../backend/app/services/exchange_receive.py)） |
| 手机读取只读范围 / 消费快照 / 按天行程快照 | **有（只读）** | `GET /exchange/scope`、`GET /exchange/expense-snapshot`、`GET /exchange/itinerary-snapshot`（两类快照默认关闭，需逐设备显式授权；`scope` 不含 `current_revision_id`） |
| 桌面更正 → 手机拉取与确认 | **有（仅成功回执）** | `POST /exchange/expense-patch/pull` 与 `POST /exchange/expense-patch/confirm`（[lan_pairing.py](../../../desktop/lan_pairing.py)）；**但 `confirm` 仅接受带 `receipt.operation` 的成功回执，无法接收无回执的冲突响应** |
| **手机修改消费金额 → 桌面** | **缺失** | `POST /exchange/expense-patch` 返回 HTTP `404 not_found`；无 `receive_expense_patch` 服务与移动→桌面更正契约。本评估用 `contracts/expense-patch-candidate.2` 参考执行器 [expense_patch_candidate.py](../../../desktop/expense_patch_candidate.py) 单独评估 |
| **手机修改行程 / 删除消费 / 冲突裁决提交** | **缺失** | 无跨端写契约、无桌面接收端点、无冲突裁决与基线重绑协议 |

---

## 3. 三种场景的实测行为（双投递顺序 + 重试）

以下手机操作由参考客户端构造；同笔金额分歧另用契约参考执行器验证，未运行 Android 应用。表中手工改基线用于观察接收行为，正式客户端重试必须保留原始意图。

共同起点 `R0`：虚构原库目标分支 `虚构苏州三日游 / 虚构园林备选` 已包含第 1 天结构化活动与基线消费 `86.35` 元（`8635` 分）。未选主分支（`8635` 分）与另一旅行 `虚构南京两日游`（`5500` 分）在全部用例结束后均保持原状、零回执、零出站队列。

### 场景 1：手机离线新增消费（`17.23` 元）同时 桌面调整第 1 天行程

| 投递顺序与步骤 | 实际响应 / 错误码 | 分支头版本 | 桌面账本 | 接收回执（`receipts`） | 出站队列（`outbound`） | 备注与重试行为 |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| **顺序 A-1**：桌面先改第 1 天活动 | `200 OK` | `R0 → R1` | `8635` 分（1 笔） | `0` | `0` | 行程标题变为「拙政园早场游览」，账本不变 |
| **顺序 A-2**：手机按旧基线 `R0` 投递 `expense.create`（`1723` 分） | **`409 baseline_conflict`**（带 `current_revision_id=R1`） | 保持 `R1` | `8635` 分（1 笔） | `0` | `0` | 尽管桌面只改了行程、未碰账本，仍因线性头版本不等被拒 |
| **顺序 A-3**：手机原字节重试（仍带 `R0`） | **`409 baseline_conflict`** | 保持 `R1` | `8635` 分（1 笔） | `0` | `0` | 幂等拒绝，零写入 |
| **顺序 A-4**（对照探针）：手机查快照得 `R1`，手工改基线为 `R1` 并复用原 `operation_id` 提交 | `200 OK`（`replayed=false`） | `R1 → R2` | **`10358` 分（2 笔）** | `1` | `0` | 双方修改均保留；重试新字节返回 `200 replayed=true`；**但随后若迟到重放原 `R0` 字节，触发 `409 intent_conflict`**（因 `expected_revision_id` 计入 `intent_sha256`） |
| **顺序 B-1**：手机先按 `R0` 投递 `expense.create`（`1723` 分）+ 原字节重试 | `200 OK` → 重试 `200 replayed=true` | `R0 → R1` | `10358` 分（2 笔） | `1` | `0` | 幂等仅入账一次 |
| **顺序 B-2**：桌面在旧页面基线 `R0` 提交改行程 + 旧基线重试 | **`409 CONFLICT`**（`当前查看的是历史版本`） | 保持 `R1` | `10358` 分（2 笔） | `1` | `0` | 零写入，阻止桌面覆盖手机已入账消费 |
| **顺序 B-3**：桌面刷新到 `R1` 后重新提交改行程 | `200 OK` | `R1 → R2` | **`10358` 分（2 笔）** | `1` | `0` | 双方修改均保留，行程与消费完整共存 |

### 场景 2：两端各离线新增一笔不同消费（桌面 `32.00` 元 vs 手机 `45.00` 元）

| 投递顺序与步骤 | 实际响应 / 错误码 | 分支头版本 | 桌面账本 | 接收回执 | 出站队列 | 备注与重试行为 |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| **顺序 A-1**：桌面先新增 `32.00` 元 + 同 `R0`/`request_id` 重试 | `200 OK` → 重试 `200`（同 `R1`） | `R0 → R1` | `11835` 分（2 笔） | `0` | **`0`** | 桌面 `request_id` 去重生效；**桌面新增消费不会入出站队列推给手机** |
| **顺序 A-2**：手机按 `R0` 投递不同 `entity_id` 的 `45.00` 元 + 原字节重试 | **`409 baseline_conflict`**（`current_revision_id=R1`） | 保持 `R1` | `11835` 分（2 笔） | `0` | `0` | 虽为不同实体，仍因头版本不等被拒；重试零写入 |
| **顺序 A-3**（对照探针）：手机读 `expense-snapshot` 得 `R1`（见 `11835` 分），手工改基线为 `R1` 投递 + 重试 | `200 OK` → 重试 `200 replayed=true` | `R1 → R2` | **`16335` 分（3 笔）** | `1` | `0` | 三笔消费在桌面共存。本探针通过已授权快照核对账本；冲突响应本身已返回当前头版本。手工改基线仅作对照 |
| **顺序 B-1**：手机先按 `R0` 投递 `45.00` 元 + 原字节重试 | `200 OK` → 重试 `200 replayed=true` | `R0 → R1` | `13135` 分（2 笔） | `1` | `0` | 幂等仅入账一次 |
| **顺序 B-2**：桌面在旧 `R0` 提交 `32.00` 元 + 旧基线重试 | **`409 CONFLICT`** | 保持 `R1` | `13135` 分（2 笔） | `1` | `0` | 零写入 |
| **顺序 B-3**：桌面刷新到 `R1` 后提交 `32.00` 元 | `200 OK` | `R1 → R2` | **`16335` 分（3 笔）** | `1` | **`0`** | 桌面账本完整含三笔，但**桌面新增消费依然无出站推送给手机** |

### 场景 3：两端把同一笔消费（起点 `17.23` 元）离线改成不同金额（桌面 `21.50` 元 vs 手机 `19.80` 元）

共同起点 `R_shared`：手机通过真实 `POST /exchange/expense-create` 创建 `exp-s3-shared`（`1723` 分），桌面提交并回执确认。

| 评估路径与步骤 | 入口性质 | 实际响应 / 错误码 | 桌面账本 / 手机账本 | 接收回执 | 桌面出站队列状态 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **缺失入口验证 (a)**：手机调用 `POST /exchange/expense-patch` 上传 `1980` 分 | 真实 LAN 服务（入口缺失） | **`404 not_found`** | 桌面保持 `1723` 分 | 仅原新增 `1` | `0` |
| **缺失入口验证 (b)**：手机误用 `POST /exchange/expense-create` 改同一 `entity_id` | 真实 LAN 服务 | 新键返 **`409 entity_exists`**；旧键改金额返 **`409 intent_conflict`** | 桌面保持 `1723` 分 | 仅原新增 `1` | `0` |
| **缺失入口验证 (c)**：桌面编辑桌面原创消费（`seed-base-exp-1`）或同时改标题与金额 | 真实桌面 API | `200 OK` | 桌面更新为新值 | `0` | **`0`**（不生成反向 `expense.patch`） |
| **顺序 A（真实桌面更正 → 真实 pull → 契约参考手机端持本地待发 `1980` 分）** | 桌面真实入口 + 手机参考实现（`expense-patch-candidate.2`） | 手机返回 **`local_pending_conflict`**（`pending_operation_id=op-mob-local-edit-1980`）；**经真实 LAN `/exchange/expense-patch/confirm` 回报时被拒为 `400 invalid_response`**；直调底层 `consume_outbound_receipt` 可记录 `last_error=local_pending_conflict` | 桌面保持 **`2150` 分**；手机保持 **`1980` 分**（零静默覆盖） | 手机远端回执 `0` | 经 LAN：`verification_pending` + `last_error=in_flight`；服务层：`verification_pending` + `last_error=local_pending_conflict`；重试 pull/apply 持续安全僵持 |
| **顺序 B1（契约样例单独评估：假想手机 `1980` 分先达 `R_shared` → 桌面旧基线 `2150` 分后达）** | 契约样例单独评估（无真实手机→桌面入口） | 手机先达提交 `ok=true`（重试 `replayed=true`）；桌面旧 `R_shared` 后达被拒 **`baseline_conflict`** | 最终保留先达 `1980` 分，桌面 `2150` 分未被静默覆写 | `1`（手机） | — |
| **顺序 B2（契约样例单独评估：桌面 `2150` 分先达 → 假想手机 `1980` 分后达）** | 契约样例单独评估 | 桌面先达提交 `ok=true`；手机旧 `R_shared` 后达及重试均返 **`baseline_conflict`** | 最终保留 `2150` 分，手机 `1980` 分未覆写 | `1`（桌面） | — |
| **分支粒度误阻断验证（B3）**：手机同分支仅有**另一无关实体**待发项，拉取桌面针对 `exp-s3-shared` 的补丁 | 契约样例单独评估 | **`local_pending_conflict`**（`pending_operation_id=op-mob-unrelated-create`） | 桌面更正被误阻断，双方均无写入 | `0` | 无法确认 |

---

## 4. 当前核心差距总结

1. **线性整支头版本锁死，无法自动吸收无交集离线修改**：`receive_expense_create` 与桌面各 `PUT`/`POST` 入口均要求 `expected_revision_id == current_head`，导致场景 1（改行程 vs 新增消费）和场景 2（两端各新增不同消费）在任何一方先行提交后，另一方都会直接撞 `409`。
2. **默认权限下，手机撞 `baseline_conflict` 后无法判断改动是否安全**：`GET /exchange/scope` 不含 `current_revision_id`，而消费快照与行程快照默认均关闭（返回 `403`），手机只拿到一个新版本 ID，无法得知桌面改了行程还是改/删了账本。
3. **`expense.create 0.1.0` 的 `expected_revision_id` 绑定在规范化意图哈希内**：若手机收到 `baseline_conflict` 后仅替换 `expected_revision_id` 并复用原 `operation_id` 重投，虽在首次拒绝无回执时可成功，但任何迟到的旧原字节重试会触发 `intent_conflict`；跨端尚无标准 rebase / 祖先版本语义。
4. **桌面 → 手机同步严重不对称**：桌面新增消费、桌面编辑桌面原创消费、桌面同时编辑消费非金额字段、桌面删除消费以及桌面改行程，均不进入 `exchange_outbound_operations`，手机只能靠显式授权的只读全量快照旁路刷新。
5. **缺少手机 → 桌面的消费编辑入口与双向契约**：桌面 LAN 服务无 `/exchange/expense-patch`（返回 `404`），亦无 `receive_expense_patch`。
6. **LAN 确认端点丢失冲突原因**：`desktop/lan_pairing.py` 的 `confirm_outbound_patch()` 硬性要求 `raw_response["receipt"]["operation"]`，导致手机按 `expense-patch-candidate.2` 返回的无回执 `local_pending_conflict` 响应被返回 `400 invalid_response`，管理页只能看到 `in_flight` 而看不到冲突状态。
7. **`local_pending_conflict` 过宽且缺少人工裁决闭环**：`expense-patch-candidate.2` 按整分支阻塞而非按实体/冲突集合阻塞；且出现真正同实体金额分歧时，双方只停留在僵持态，缺少向用户展示「桌面 21.50 vs 手机 19.80」并提交裁决的入口。

---

## 5. 合并规则建议：哪些可自动合并 vs 哪些必须让用户选择

### 5.1 可安全自动保留双方修改的条件（需全部满足）

1. **场景 1（不同子域无交集修改：桌面调整行程 vs 手机新增独立消费）**
   - 手机新增消费的 `day`、`activity_id`、`budget_item_id`、`receipt_ids` 均为空（当前 `0.1.0` 冻结子集天然满足），且 `expected_revision_id` 确为当前分支头的**有效祖先版本**（同一 `(dataset_id, travel_id, branch_id)`）；
   - 从 `expected_revision_id` 到 `current_head` 的所有桌面修订未归档旅行、未引入重复 `entity_id`，且当前分支消费数 `< 2000`；
   - 满足上述条件时，桌面可在当前头版本上安全重放该笔 `expense.create`（追加为新线性版本 `R_head+1`），并在回执中记录实际合并落点 `merged_onto_revision_id` / `result_revision_id`，**双方修改完整保留**。
2. **场景 2（同子域内严格不相交的新增消费：两端各新增不同 `entity_id`）**
   - 两端新增消费的 `entity_id` 不同、`operation_id` 独立，且均为不关联同一共享票据/预算项的独立新增；
   - `expected_revision_id` 是当前分支头的有效祖先版本，合并后总数 `<= 2000`；
   - 两笔消费满足可交换律（总额相加一致，仅版本链顺序固定为实际提交顺序），可安全自动保留两端全部新增消费，并需同步回传使手机也能看到桌面新增的消费。
3. **无冲突的跨实体更正**
   - 手机待发队列中仅含 `exp-B` 的新增/修改，而桌面下发针对 `exp-A` 的 `expense.patch`（`exp-A != exp-B`，且无关联退款/预算约束），可将 `local_pending_conflict` 收窄为**实体/冲突集粒度**，允许对 `exp-A` 正常应用（同时保留 `exp-B` 待发）。

### 5.2 必须让用户显式选择（严禁静默覆盖或 LWW 自动裁决）的情况

1. **场景 3（同一笔消费的同字段值分歧）**：例如桌面改为 `21.50` 元、手机离线改为 `19.80` 元。时间戳不可信（离线设备时钟可漂移），严禁静默按最后写入覆盖（LWW），必须展示共同起点 `17.23`、桌面 `21.50`、手机 `19.80`，由用户明确选择保留哪一方或输入新金额。
2. **同一笔消费的修改 vs 删除冲突**：一方修改金额/备注，另一方删除该消费（或撤销记账）。
3. **存在外键/语义依赖的跨子域编辑**：若未来开放消费绑定 `day` / `activity_id` / `budget_item_id` / `receipt_ids`，而桌面离线删除或重排了对应的日程、活动、预算项或票据，必须提示用户确认新归属或解除关联。
4. **同笔消费的多字段语义耦合修改**：如一方修改金额、另一方修改币种或关联退款/报销（`adjustments`），或桌面同时修改标题/备注与金额而手机改了金额。
5. **跨分支或非祖先基线**：`expected_revision_id` 不在当前分支历史链上（例如发生回滚/分叉切链），必须拒绝自动合并并提示用户核对分支。

---

## 6. 是否需要新契约

**结论：需要另立新候选契约，不得原地修改已冻结的 `ledger-v1 0.1.0` 与 `expense-create 0.1.0`。**

建议保持现有冻结包和已验收候选原字节不变，后续若进入实现阶段，按最小切片分步引入新候选版本：

1. **祖先基线自动合并 / 明确重绑（`travelflow.expense-create` 新候选，如 `0.2.0-candidate.1`）**：
   - 保留 `0.1.0` 严格线性头校验兼容；新候选允许桌面在满足 §5.1 条件时基于祖先 `expected_revision_id` 自动合并到 `current_head`，并在回执中显式返回 `base_revision_id`、`applied_onto_revision_id` 与 `result_revision_id`（避免客户端改写原意图导致 `intent_conflict`）。
2. **双向消费更正与冲突回报/裁决（`travelflow.expense-patch` 新候选，如 `0.2.0-candidate.1`）**：
   - 将 `expense.patch` 扩展为双向（补齐手机 → 桌面入口与接收服务），把 `local_pending_conflict` 收窄到冲突实体集合而非整分支；
   - 在 `/exchange/expense-patch/confirm`（或独立回报信封）允许无回执的结构化冲突回报（携带 `operation` 键与 `error=local_pending_conflict` / `local_value`），使桌面管理页能真实展示冲突供用户裁决。
3. **桌面新增消费与变更摘要下发（新候选，如 `travelflow.branch-delta-candidate` 或扩展只读快照/出站队列）**：
   - 解决场景 2 中桌面新增消费无法同步回手机、以及默认权限下手机无法获知基线变更原因的问题。
