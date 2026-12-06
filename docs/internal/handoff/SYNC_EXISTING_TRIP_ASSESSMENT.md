# 现有桌面旅行接入同步范围的可行性对比评估（路线图第 8 项）

- **基线提交**：`dec81bb`
- **验证边界**：全部实验在 `pytest` 临时目录（`tmp_path`）中运行，通过正常桌面应用 FastAPI 路由（`POST /api/sessions`、`POST /api/chat`、`POST /api/sessions/{id}/branches`、`POST /api/versions/{vid}/expenses`、`PUT /api/versions/{vid}/expenses/{eid}`）创建临时虚构旅行（`虚构苏州三日游`，含「主方案」与分叉「虚构园林备选」分支及初始桌面消费 `86.35` 元）。不接触个人数据库、不读取 `.env`、不修改任何现有产品 UI、运行时或已发布跨端契约。
- **可复跑测试套件**：[`backend/tests/test_sync_source_paths_assessment.py`](../../../backend/tests/test_sync_source_paths_assessment.py)

---

实验以 HTTPS 测试客户端代行手机请求，使用临时库及真实业务路由。下文的备份、归属保护与副本身份策略属于产品建议，仍待选型。

## 1. 结论摘要

| 对比维度 | 路径 A：原库直接授权 | 路径 B：显式创建独立副本（D1 备份恢复） |
| :--- | :--- | :--- |
| **账本真值来源** | **单一账本（原库）**；手机新增消费、桌面新增/更正全部落在原库，无双账本分叉。 | **多份独立账本（原库 + 副本 1 + 副本 2…）**；副本与原库从此分道扬镳，当前无自动回并机制。 |
| **原库安全边界** | 手机同步与桌面反向更正直接写入原库；必须先有 D1 备份与明确授权确认，且不能跨 WSL/Windows 混开同一库文件。 | **原库零写入**；无论手机写入、桌面在副本改账还是撤权，原库账本、回执和待发队列均保持 `0` 改动。 |
| **最大工程风险** | 缺少日常库专属同步门禁、持久化 `dataset_id`、`application` 模式归属/协同约束及事前自动备份保护。 | **双边分叉（split-brain）与重复导入撞车**：若重复导入复用旧 `dataset_id`，旧手机重连会遇到“身份未变但历史回执消失、账本静默回退”的严重错位。 |
| **建议前置条件** | 适合把同步作为**真实旅行长期日常能力**；落地前须补齐：非测试库身份标识与持久化 `dataset_id`、启动同步前强制/引导 D1 备份、`application` 实例与同步服务同机同模式协同、撤权后待发队列治理。 | 适合**短期试跑/只读验证/不愿触碰个人原库**的保守入口；若选用此路径，必须强约束：**每次创建独立副本都生成全新 `dataset_id` 并强制重绑或失效旧授权**，并在界面明确告知“原库与副本互不同步、无自动回并”。 |

---

## 2. 现有代码实测核对（可复用部分 vs 现状缺口）

通过直接运行 `test_preflight_normal_app_db_and_d1_copy_rejected_by_current_handoff_gate` 核实：

### 2.1 可直接复用的能力
1. **正常应用库已具备同步所需数据表**：[`backend/app/storage/database.py`](../../../backend/app/storage/database.py) 在建库时已自动创建 `exchange_operation_receipts` 与 `exchange_outbound_operations`，并开启 `WAL`、`busy_timeout=5000` 和外键约束。
2. **业务路由与检查点恢复链路已贯通**：[`backend/app/api/routes_itinerary.py`](../../../backend/app/api/routes_itinerary.py) 的 `PUT /api/versions/{vid}/expenses/{eid}` 自动调用 `find_received_expense_origin` 与 `save_expense_patch_with_outbox`；`_save_revision` 与分叉接口均会调用 `recover_exchange_checkpoint`，可在同步服务写入 `checkpoint_id=NULL` 的版本后由正常应用无缝接续编辑。
3. **D1 备份/恢复工具开箱可用**：[`desktop/backup.py`](../../../desktop/backup.py) 的 `create_backup` + `restore_backup` 使用只读快照与 `sqlite3.Connection.backup()` 整库复制到新目录，自动剥离 `.travelflow-owner.json` 与 `.travelflow.lock` 边车文件，并校验 `integrity_check`、`foreign_key_check` 与 SHA-256。
4. **跨端身份核对与版本护栏已就位**：`GET /exchange/scope`（`0.1.0-candidate.2`）与单调递增 `grant_version`（[`desktop/lan_pairing.py`](../../../desktop/lan_pairing.py)）已能在线拦截过时授权请求（`409 grant_version_mismatch`）与旧 `dataset_id` 投递（`403 unauthorized`）。

### 2.2 实测确认的现状缺口
1. **隔离库硬门禁同时拒绝原库与 D1 副本**：[`backend/scripts/handoff_database.py`](../../../backend/scripts/handoff_database.py) 的 `validate_handoff_database()` 要求 SQLite 文件头 `PRAGMA application_id == 0x54465033 ('TFP3')` 且存在 `handoff_trip_meta` 表。实测：
   - 正常应用创建的 `travel.sqlite`：`PRAGMA application_id == 0`，无 `handoff_trip_meta` -> `validate_handoff_database` 与 `ForegroundPairingServer(trip_db=...)` 均直接抛出 `ValueError("invalid_handoff_database")`。
   - D1 `restore_backup` 恢复出的 `copy/travel.sqlite`：完整保留原库 `travel_id / branch_id / version_id` 与账本内容，但同样 `application_id == 0` 且无 `handoff_trip_meta` -> 同样被直接拒绝。
2. **正常应用库缺少一等 `dataset_id` 持久化**：当前 `dataset_id` 仅由 `exchange_trip_handoff.py init-trip` 写入 `handoff_trip_meta` 和 `lan-sync/context.json`。若接入真实库或 D1 副本，必须决定 `dataset_id` 存在库内元数据表还是控制目录中，以及复制/恢复时如何避免碰撞。
3. **运行期归属锁与同步服务未统一**：
   - [`desktop/runtime.py`](../../../desktop/runtime.py) 的 `check_database_owner()` 通过 `travel.sqlite.travelflow-owner.json` 严格禁止用 `application-qa` 打开已归属 `application` 的原库（实测抛出 `数据库已归属其他运行方式或项目位置`）。
   - `desktop/lan_pairing.py` 目前不获取 `.travelflow.lock`，而是靠同机同模式 SQLite WAL `BEGIN IMMEDIATE` 与正常应用并发读写（本轮实测同机 Linux 上交替写入同一 WAL 库，未制造同时提交，但不能防止用户跨 WSL/Windows 同时打开同一 NTFS 库文件）。
4. **撤权后桌面继续改账仍会写入 `unsent` 待发更正（两条路径共同发现）**：
   - `routes_itinerary.py:861` 调用的 `find_received_expense_origin()` 仅查询当前业务库里的 `exchange_operation_receipts`，不读取 `pairing.sqlite` 的设备撤权状态。
   - 实测：设备撤权后，桌面在正常页面修改该设备曾提交的消费金额，账本正常更新，但仍会向 `exchange_outbound_operations` 追加一条 `unsent` 记录；被撤权手机无法拉取（`403 device_revoked`），该设备保持撤销状态期间无法领取这些待发项。

---

## 3. 四类核心场景实测账本变化对照

两条路径均从同一份正常应用临时库起步：
- 初始原库主方案账本：**`86.35` 元**（`虚构评弹茶座`，桌面创建）；备选分支 **`0.00` 元**。
- 手机首笔离线消费提交：**`17.23` 元**（`平江路苏式面`，`op-*-mobile-1`）。
- 注：为在不弱化生产门禁的前提下跑通真实 `ForegroundPairingServer`，测试仅在验证完“原始库与 D1 副本均被拒绝”后，于临时目录中由测试夹具补齐 `handoff_trip_meta` 与 `application_id`；生产代码零改动。

### 3.1 场景一：两边继续编辑

| 操作步骤 | 路径 A（原库直接授权）账本变化 | 路径 B（D1 独立副本 1）账本变化 |
| :--- | :--- | :--- |
| 1. 手机提交 `expense.create`（`+17.23`） | **原库主方案**变为 **`103.58` 元**（正常应用 `GET /api/versions/...` 立即可见）；原库备选分支仍 `0.00`。 | **仅副本 1 主方案**变为 **`103.58` 元**；**原库主方案保持 `86.35` 元**（0 手机消费、0 回执、0 待发）。 |
| 2. 桌面在原库新增消费（`+35.00`，`拙政园门票`） | **原库主方案**变为 **`138.58` 元**；手机用旧基线版本再写被正确拒绝（`409 baseline_conflict`），原库保持 `138.58`。 | **仅原库主方案**变为 **`121.35` 元**（`86.35 + 35.00`）；**副本 1 仍为 `103.58` 元**，完全看不到原库新增的 `35.00`。 |
| 3. 桌面更正手机消费金额（`17.23 -> 21.50`） | **原库主方案**变为 **`142.85` 元**（`86.35 + 35.00 + 21.50`），原库原子入队 `1` 条 `unsent` `expense.patch`，手机拉取确认后变为 `confirmed`。 | 只能在**副本 1**中改到该笔手机消费：**仅副本 1 主方案**变为 **`107.85` 元**（`86.35 + 21.50`），在副本 1 入队并确认 `1` 条 `expense.patch`；**原库仍为 `121.35` 元**（0 手机消费、0 回执、0 待发）。 |
| 4. 副本 1 再改一次金额未拉取（`21.50 -> 24.00`） | （同上单一路径，略） | **副本 1** 变为 **`110.35` 元**且队列为 `["confirmed", "unsent"]`；**原库仍为 `121.35` 元**。双方历史头版本已完全分叉（`split-brain`）。 |

### 3.2 场景二：重复导入 / 重复授权

| 操作步骤 | 路径 A（同一原库再次授权） | 路径 B（从已编辑的原库 `121.35` 再次 D1 备份/恢复生成副本 2） |
| :--- | :--- | :--- |
| **哪份账本存在 / 变化** | 仍是**唯一原库**（`142.85` 元、已有回执和队列完全保留），仅 `pairing.sqlite` 中 `grant_version` 递增（`gv1 -> gv2`）。 | 新建出**副本 2**（初始 **`121.35` 元**，含原库 `86.35 + 35.00`，**不含**副本 1 的手机消费 `24.00`、回执和未拉取的 `unsent` 更正）；**副本 1（`110.35` 元）连同其未拉取更正滞留在磁盘上**，不会被合并进原库或副本 2。 |
| **子场景 B2a（危险反例：副本 2 复用旧 `dataset_id` 且未改绑）** | 不适用（路径 A 无副本切换）。 | **严重静默错位**：因 D1 保留相同 `(travel_id, branch_id)`，`GET /exchange/scope` 返回与副本 1 **完全一致**的 `(dataset_id, travel_id, branch_id, gv1)`；但 `receipt-lookup` 对此前已确认的 `op-b-mobile-1` 突然返回 `not_found_at_settled_read`，`expense-snapshot` 静默丢失手机 `24.00` 消费而显示原库 `121.35`，`expense-patch/pull` 返回空列表（副本 1 的 `unsent` 更正静默消失），旧基线写入报 `409 baseline_conflict`。 |
| **子场景 B2b（安全约束：副本 2 分配新 `dataset_id` + 显式改绑）** | 旧 `gv1` 请求被 `409 grant_version_mismatch` 拒绝；重查 `scope` 拿 `gv2` 后无缝续用原库。 | `grant_version` 递增为 `gv2`：旧手机携带 `gv1` 立即报 `409 grant_version_mismatch`，未带 `grant_version` 但沿用旧 `dataset_id` 的旧客户端立即报 `403 unauthorized`；重查 `scope` 显式看到**新 `dataset_id`**，防止静默混账。此后手机向副本 2 记账（`+9.50`）**仅改变副本 2（`130.85` 元）**，原库（`121.35`）与副本 1（`110.35`）均不变。 |

### 3.3 场景三：旧手机重连

| 场景 | 路径 A | 路径 B |
| :--- | :--- | :--- |
| **同步服务重启后旧手机重连** | 使用原 `device_token` 连接：`GET /exchange/scope` 返回相同 `dataset_id / travel_id / branch_id / gv2`；`receipt-lookup` 返回 `committed`；`expense-snapshot` 返回原库最新 `142.85`；`itinerary-snapshot` 返回原库 3 天行程。 | 若仍指向副本 1：重连到**副本 1**（`110.35`，回执 `committed`，看不到原库 `35.00`）。<br>若已重复导入切换到副本 2：<br>- 复用 `dataset_id`（B2a）时**静默错位**（见 3.2）；<br>- 新 `dataset_id` + 改绑（B2b）时**显式失效并切换数据集**（手机端需按新数据集重建缓存，无法自动继承副本 1 的历史回执与未发更正）。 |

### 3.4 场景四：撤权后

| 检查项 | 路径 A（原库直接授权） | 路径 B（D1 独立副本） |
| :--- | :--- | :--- |
| **旧设备撤销后实测的接口** | `scope` / `expense-snapshot` / `itinerary-snapshot` / `receipt-lookup` / `expense-patch/pull` 全部立即返回 **`403 device_revoked`**。 | 副本 2 的 `scope` 和 `expense-snapshot` 返回 **`403 device_revoked`**。 |
| **已有历史数据去向** | **原库保留**全部已提交手机消费（`21.50`）、回执和版本记录（`142.85` 元）。 | **原库从未被写入**（`121.35` 元，0 手机消费/回执/待发）；**副本 1（`110.35`）与副本 2（`130.85`）各自保留**其已提交手机消费与回执。 |
| **撤权后桌面再改该笔消费金额** | 改原库 `21.50 -> 25.00`：**原库变为 `146.35` 元**，且原库 `exchange_outbound_operations` 追加 1 条新的 `unsent` 记录（队列变为 `["confirmed", "unsent"]`）；旧手机拉取仍被 `403 device_revoked` 拒绝。 | 改副本 2 `9.50 -> 12.00`：**仅副本 2 变为 `133.35` 元**并在副本 2 追加 1 条 `unsent` 记录；**原库（`121.35`）与副本 1（`110.35`）均零变化**；旧手机拉取仍被 `403 device_revoked` 拒绝。 |

---

## 4. 风险汇总与方案决策建议

### 4.1 两条路径的核心风险
1. **路径 A（原库直接授权）的核心风险**：
   - **直接写入日常个人库**：一旦出现误操作、协议缺陷或异常关机，受影响的是用户的真实旅行账本；因此必须配套“开启同步前显式 D1 备份（或校验最近备份）”与明确的用户确认。
   - **运行模式与并发锁边界**：同步服务与 `application` 主应用需同机同 OS 模式运行；绝不允许在 WSL 与 Windows 同时打开同一 NTFS 上的 `travel.sqlite`。
   - **撤权后队列滞留**：撤权后原库仍会为原手机消费的金额更正写入 `unsent` 待发项，后续管理页或清理机制需能识别“已撤权设备的滞留待发项”，避免界面长期显示无法送达的“待发更正”。
2. **路径 B（显式独立副本）的核心风险**：
   - **双账本分叉无回并**：用户很容易误以为“导出同步副本”后在原库或副本里的编辑会互通；实测两边立即分叉，且当前无合并回原库的能力。
   - **重复导入的高危静默错位**：若工程上不小心复用同一 `dataset_id` 或跳过改绑，旧手机 `scope` 校验会全部通过，却在副本 2 上看到消失的回执、回退的账本和静默丢失的待发更正。
   - **多副本残留管理成本**：每次重复导入都会在磁盘留下孤儿副本（如副本 1 中的 `110.35` 与未拉取更正），增加用户“我到底该打开哪份旅行”的认知负担。

### 4.2 供拍板的决策建议
- **如果目标是把手机记账变成日常真实旅行的正式闭环**：建议选择 **路径 A（原库直接授权）**，并在实现产品入口前先补齐 4 项最小硬性前提：
  1. 定义独立于 `handoff_trip_meta`（测试隔离库专用）的**正式同步库授权标识与持久化 `dataset_id`**，保留测试隔离库门禁不混用；
  2. 首次将原库纳入同步前，**自动或强制引导执行一次 D1 备份**，提供可恢复到独立目录的备份，并另行核对恢复后的设备身份及待发记录；
  3. 统一同步服务与 `desktop.runtime`（`application` 模式）的数据库归属校验，严格阻止跨 WSL/Windows 混开；
  4. 在管理页与 `exchange_outbox` 处理好**已撤权设备的待发更正展示/抑制策略**（避免误导用户以为仍能送达）。
- **如果当前阶段仍以“零风险保护个人原库、先让用户拿真实旅行做单次试跑”为首要目标**：可先采用 **路径 B（显式独立副本）** 作为过渡入口，但必须在实现时锁死 3 条硬约束：
  1. 复用 `desktop/backup.py` 生成独立副本后，**强制为每个副本分配全局唯一的新 `dataset_id`**，绝不允许重复导入沿用旧 `dataset_id`；
  2. 切换到新副本时**强制刷新授权（显式改绑或清空旧授权）**，确保旧手机 `grant_version` 与旧 `dataset_id` 立刻失效；
  3. 管理页醒目标注“当前同步的是独立副本，不会自动回写原库”，并在重新导入前提醒检查旧副本中尚未回并的手机消费与待发更正。

---

## 5. 可复跑验证命令

在仓库根目录执行（使用后端虚拟环境，不触碰任何个人库或 `.env`）：

```bash
cd backend
.venv/bin/pytest -vv tests/test_sync_source_paths_assessment.py
```

最近一次复跑结果：`3 passed`（覆盖前置门禁与归属校验、路径 A 全生命周期四场景、路径 B 全生命周期含 B2a/B2b 重复导入与四场景）。
