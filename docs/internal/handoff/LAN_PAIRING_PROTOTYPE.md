# 同网前台配对原型说明（阶段四 · Android 可复用握手）

本原型实现位于 [lan_pairing.py](../../../desktop/lan_pairing.py)，回归测试位于 [test_lan_pairing.py](../../../desktop/tests/test_lan_pairing.py)。原型仅在前台显式启停、仅暴露虚构旅行数据（来自 `desktop/tests/fixtures/d1/expected.json`），不打开个人数据库或 `.env`，不安装后台常驻服务。

## 1. 认证与加密机制

- **传输层加密**：标准 OpenSSL ECDSA P-256 自签名 X.509 证书 + TLS 1.2+/1.3（`ssl.TLSVersion.TLSv1_2` 及以上），服务端证书包含 `IP:127.0.0.1` 与绑定地址的 SAN。
- **证书指纹固定（Pinning）与初始可信传递**：
  - 当前原型用 serve --open-pairing 的前台 JSON 展示地址、端口和一次性配对信息，供手机从桌面屏幕核对；二维码属于后续界面。配对信息**必须带外（out-of-band）包含** `host`、`port`、`cert_sha256`（服务端证书 DER 字节的 64 位小写十六进制 SHA-256）、`pairing_session_id` 与 6 位 `pairing_code`。
  - **Android 必须从桌面屏幕／二维码等可信带外通道取得初始 `cert_sha256`**，并在每次 TLS 握手后核对对端证书 DER SHA-256 与该固定指纹完全一致；**禁止**在未固定指纹前先明文或免校验调用 `GET /health` 来“自动信任”局域网返回的地址或证书指纹（否则同网中间人可替换证书与指纹）。
- **首次配对双方确认（SAS）与延迟激活**：
  1. 桌面在前台生成一次性短时效配对会话（`pairing_session_id` + 6 位 `pairing_code`，默认 120 秒过期）。
  2. 手机在固定证书 TLS 上提交 `POST /pair/request`，双方独立按 `HMAC-SHA256(key=pairing_code, msg=cert_sha256|pairing_session_id|device_id|client_nonce|server_nonce)` 取前 4 字节大端无符号整数模 `1000000` 得到 6 位核对码 `sas_code`（零填充）。
  3. 桌面用户核对设备名与 6 位 `sas_code` 后，通过**仅监听 `127.0.0.1` 且受 `0600` 私有 `X-Control-Token` 保护的控制面**显式批准（LAN HTTPS 监听端口不暴露任何 `/control/*` 路径）。批准后请求进入**待领取（`approved_pending_claim`）**状态，**此时不写入也不覆盖 `paired_devices` 中的已有凭据**（同设备重配若在领取前中断，旧凭据完整保留）。
  4. 手机在配对有效期内提交 `POST /pair/complete` 携带同一 `sas_code` 与 `client_nonce`，服务端校验未过期、未被撤销后，**此刻才原子激活** 256 位随机 `device_token`（仅保存 `SHA-256` 哈希至 `pairing.sqlite`）并一次性返回给手机（`POST /pair/complete` 不可重放）。若请求超时过期、被撤销或桌面重启，未完成请求即刻失效。
  5. 若服务端已处理领取、手机却未收到响应，旧凭据此时已被替换。手机重新发起一次配对并由桌面再次批准。
- **重连与撤销**：
  - 已配对设备在固定证书 TLS 上携带 `Authorization: Bearer <device_token>` 与 `X-Device-Id: <device_id>` 访问 `GET /trip/fictional`；服务端显式停止并重开后仍可重连。
  - 桌面撤销设备后，`paired_devices.status` 置为 `revoked`，访问立即返回 `403 device_revoked`（零数据返回）且重启后持续生效。未配对或错误 token 返回 `401 unauthorized`。

## 2. Android 可复用最小请求样例

### 2.1 健康检查（不含旅行数据）

```http
GET /health HTTP/1.1
Host: <desktop_ip>:<port>
```

```json
{
  "ok": true,
  "status": "ok",
  "protocol": "travelflow-lan-pairing/0-draft",
  "cert_sha256": "<64-hex-der-sha256>"
}
```

### 2.2 首次配对步骤 1：手机发起请求（尚未授权读数据）

```http
POST /pair/request HTTP/1.1
Content-Type: application/json

{
  "pairing_session_id": "<session_id>",
  "pairing_code": "123456",
  "device_id": "android-pixel-1",
  "device_name": "Pixel 9",
  "client_nonce": "<32-hex-random>"
}
```

响应（`200 OK`，此时 `GET /trip/fictional` 仍返回 `401 unauthorized`）：

```json
{
  "ok": true,
  "request_id": "<24-hex>",
  "server_nonce": "<32-hex>",
  "sas_code": "482910",
  "status": "awaiting_desktop_confirm"
}
```

### 2.3 首次配对步骤 2：桌面显式批准后，手机一次性领取凭据

```http
POST /pair/complete HTTP/1.1
Content-Type: application/json

{
  "request_id": "<24-hex>",
  "device_id": "android-pixel-1",
  "client_nonce": "<32-hex-random>",
  "sas_code": "482910"
}
```

- 桌面尚未批准时返回 `409 {"ok":false,"error":"awaiting_desktop_confirm"}`。
- 桌面批准后返回 `200 OK`（仅此一次，重放返回 `409 token_already_delivered`）：

```json
{
  "ok": true,
  "status": "paired",
  "device_id": "android-pixel-1",
  "device_token": "<base64url-256bit>",
  "cert_sha256": "<64-hex-der-sha256>"
}
```

### 2.4 已配对重连读取虚构旅行

```http
GET /trip/fictional HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-pixel-1
```

- 已配对且活跃：`200 OK` 返回虚构旅行摘要（`fictional_only: true`、`travel_id: "92ba6a148a17"`、`sample_expense_amount_cents: 8635`）。
- 未配对 / 错 token：`401 {"ok":false,"error":"unauthorized"}`。
- 已撤销：`403 {"ok":false,"error":"device_revoked"}`。

### 2.5 已配对且已绑定作用域：投递正式 0.1.0 `expense.create`

设备撤销或同一设备 ID 成功重新领取凭据后，桌面需重新绑定业务授权。普通重连继续使用既有凭据和绑定。

启动服务端时须显式传入经 `init-trip` 创建的隔离旅行库 `--trip-db <travel.sqlite>`，并由桌面经本地控制面绑定已配对设备到获准的业务设备身份与旅行分支：

```sh
backend/.venv/bin/python -m desktop.lan_pairing bind-exchange \
  --state-dir /tmp/travelflow-lan-proto \
  --device-id android-paired-1 \
  --dataset-id p3-d1-handoff-dataset \
  --source-device-id android-business-1 \
  --travel-id 92ba6a148a17 \
  --branch-id f4f921d01f4e
```

移动客户端携带固定证书 TLS 与已配对凭据，直接发送持久保存的 0.1.0 原命令字节（不重排、不改写）：

```http
POST /exchange/expense-create HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
Content-Type: application/json; charset=utf-8

{"profile":"p1-host-control-1","kind":"expense.create","operation":{"dataset_id":"p3-d1-handoff-dataset","source_device_id":"android-business-1","operation_id":"op-https-metro-1"},"target":{"travel_id":"92ba6a148a17","branch_id":"f4f921d01f4e","entity_id":"https-metro-1"},"expected_revision_id":"9639db1eb3b8","payload":{"title":"机场快轨","amount_cents":1723,"currency":"CNY","paid_on":null,"category":"transport","day":null,"activity_id":null,"notes":"HTTPS 实连测试","receipt_ids":[],"allow_shared_receipts":false,"budget_item_id":null,"settles_budget":false}}
```

- 首次提交成功或同键原意图重放：`200 OK`，返回完整 0.1.0 原始回执（含 `replayed`、`state: "committed"`、`receipt.result_revision_id`、`receipt.intent_sha256`）。
- 已配对但未绑定旅行授权：`403 {"ok":false,"error":"exchange_not_authorized"}`（零写入）。
- 伪造 `source_device_id` 或投向未授权分支：`403 {"ok":false,"error":"unauthorized"}`（零写入）。
- 设备已撤销：`403 {"ok":false,"error":"device_revoked"}`（零写入）。
- 冲突（同键异意图 / 过期基线 / 实体已存在）：`409` 并返回原契约错误码。

### 2.6 已配对且已绑定作用域：独立查询 `receipt.lookup`

```http
POST /exchange/receipt-lookup HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
Content-Type: application/json; charset=utf-8

{"profile":"p1-host-query-1","kind":"receipt.lookup","operation":{"dataset_id":"p3-d1-handoff-dataset","source_device_id":"android-business-1","operation_id":"op-https-metro-1"}}
```

- 命中已提交回执：`200 OK`，返回 `state: "committed"` 及含 `intent_sha256`、`result_revision_id` 的完整回执；未授权或已撤销分别返回 `403 unauthorized` / `403 device_revoked` 且不泄露回执。

### 2.7 已配对且已绑定作用域：手机主动领取 `expense.patch` 待发原命令

沿用手机主动连接桌面的方式，手机在固定证书 TLS 上调用 `POST /exchange/expense-patch/pull`，桌面按 `(dataset_id, travel_id, branch_id, 原记账设备 source_device_id)` 过滤仅属于该设备的待发更正命令，复用 `prepare_outbound_delivery` 持久标记 `verification_pending` 后返回原始字节：

```http
POST /exchange/expense-patch/pull HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
Content-Type: application/json; charset=utf-8

{}
```

响应（`200 OK`）：

```json
{
  "ok": true,
  "items": [
    {
      "operation_id": "op-desktop-patch-...",
      "dataset_id": "p3-d1-handoff-dataset",
      "source_device_id": "desktop-device-1",
      "expected_revision_id": "<R1>",
      "source_revision_id": "<R2>",
      "entity_id": "https-metro-1",
      "intent_sha256": "<64-hex>",
      "delivery_state": "verification_pending",
      "raw_command_json": "{\"profile\":\"p1-host-control-1\",\"kind\":\"expense.patch\",...}"
    }
  ]
}
```

- 若拉取响应丢失，手机再次调用 `POST /exchange/expense-patch/pull` 仍可重领完全相同的 `raw_command_json` 原字节。
- 其他业务设备、未绑定授权或已撤销设备无法领取（分别返回空列表 / `403 exchange_not_authorized` / `403 device_revoked`）。

### 2.8 已配对且已绑定作用域：手机交回 `expense.patch` 完整回执

手机应用 `raw_command_json`（或本地查询已提交回执）后，将完整移动回执 JSON 直接提交到 `POST /exchange/expense-patch/confirm`：

```http
POST /exchange/expense-patch/confirm HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
Content-Type: application/json; charset=utf-8

{
  "ok": true,
  "state": "committed",
  "receipt": {
    "operation": {
      "dataset_id": "p3-d1-handoff-dataset",
      "source_device_id": "desktop-device-1",
      "operation_id": "op-desktop-patch-..."
    },
    "kind": "expense.patch",
    "canonical_profile": "p1-host-intent-c14n-1",
    "intent_sha256": "<64-hex>",
    "effect": "changed",
    "result_revision_id": "m-rev-2",
    "synced_desktop_revision_id": "<R2>",
    "travel_id": "92ba6a148a17",
    "branch_id": "f4f921d01f4e",
    "entity_id": "https-metro-1",
    "origin_direction": "received"
  }
}
```

- 桌面核对归属（数据集、旅行、分支、原记账设备）及完整回执字段后，原子保存 `confirmed_mobile_revision_id` 并标记 `confirmed`（`200 OK`）；重复提交返回 `200 OK`（`already_confirmed: true`）且不重复写账；重启桌面后待发队列为 0。
- 错配回执保持 `verification_pending` 返回 `400 receipt_mismatch`；其他设备、未绑定授权或已撤销设备返回 `403`。

### 2.9 已配对且已获独立快照授权：只读消费账本快照（候选 `0.1.0-candidate.1`）

详见 [contracts/expense-snapshot-candidate/SPEC.md](../../../contracts/expense-snapshot-candidate/SPEC.md)。整分支消费快照读取由独立权限位 `can_read_expense_snapshot` 控制（旧授权与默认 `bind-exchange` 均默认关闭，须通过管理页或 `/control/devices/snapshot-permission`、`bind-exchange --allow-expense-snapshot` 明确授予）。已获快照读取授权的手机在固定证书 TLS 上调用 `GET /exchange/expense-snapshot`（严格按当前活跃凭据绑定的 `(dataset_id, travel_id, branch_id, source_device_id)` 一致读取，不接受 URL 查询参数切换分支）：

```http
GET /exchange/expense-snapshot HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
```

- 已授予快照读取：`200 OK`，返回 `access_mode: "read_only"`、当前分支头 `revision_id` / `revision_seq`、消费明细（每条均 `mobile_editable: false`）、`ledger_summary`（含 `is_complete_trip_total`、`included_cny_paid_cents` 与 `excluded_adjustment_count`）、`coverage` 覆盖边界说明与 `snapshot_sha256`。
- 未配对：`401 {"ok":false,"error":"unauthorized"}`；已配对未授权旅行：`403 {"ok":false,"error":"exchange_not_authorized"}`；已授权旅行但未授予独立快照读取权限（含旧授权默认关闭或已单独撤销快照权限）：`403 {"ok":false,"error":"unauthorized"}`；已撤销设备：`403 {"ok":false,"error":"device_revoked"}`。

### 2.10 已配对且已获独立行程授权：按天只读行程快照（候选 `0.1.0-candidate.1`）

详见 [contracts/itinerary-day-snapshot-candidate/SPEC.md](../../../contracts/itinerary-day-snapshot-candidate/SPEC.md)。按天行程快照由独立权限位 `can_read_itinerary_snapshot` 控制（与 `can_write`、`can_lookup_receipt`、`can_read_expense_snapshot` 均独立；旧授权与默认 `bind-exchange` 均默认关闭，须通过管理页、`/control/devices/itinerary-snapshot-permission` 或 `bind-exchange --allow-itinerary-snapshot` 明确授予）。已获行程读取授权的手机在固定证书 TLS 上调用 `GET /exchange/itinerary-snapshot`（严格按当前活跃凭据绑定的 `(dataset_id, travel_id, branch_id)` 一致读取，不接受 URL 查询参数切换分支）：

```http
GET /exchange/itinerary-snapshot HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
```

- 已授予行程读取：`200 OK`，返回 `access_mode: "read_only"`、当前分支头 `revision_id` / `revision_seq`、源数据 `departure_date`、按源天序与活动序保留的 `days`（含空天、缺失时间留空 `null` 且不推算、每条活动 `mobile_editable: false`）、`summary`、`coverage` 与 `snapshot_sha256`。
- 未配对：`401 {"ok":false,"error":"unauthorized"}`；已配对未授权旅行：`403 {"ok":false,"error":"exchange_not_authorized"}`；仅有消费同步或消费快照权限而未授予行程读取（含旧授权默认关闭或单独撤销行程权限）：`403 {"ok":false,"error":"unauthorized"}`；已撤销设备：`403 {"ok":false,"error":"device_revoked"}`。

### 2.11 已配对且已授权旅行：只读查询本机权威授权作用域与授权版本绑定（候选 `0.1.0-candidate.1` / `0.1.0-candidate.2`）

详见 [contracts/exchange-scope-candidate/SPEC.md](../../../contracts/exchange-scope-candidate/SPEC.md)（`0.1.0-candidate.1`）与 [contracts/exchange-scope-candidate.2/SPEC.md](../../../contracts/exchange-scope-candidate.2/SPEC.md)（`0.1.0-candidate.2`）。已配对且已获桌面授权的手机仅凭自身活跃凭据调用 `GET /exchange/scope`（精确匹配路径，拒绝 URL 查询参数并返回 `404`），查询桌面当前实际授予本机的 `dataset_id`、`travel_id`、`travel_title`、`branch_id`、`branch_title`、`paired_device_id`、`source_device_id`、4 项严格布尔权限及规范化摘要 `scope_sha256`：

```http
GET /exchange/scope HTTP/1.1
Authorization: Bearer <device_token>
X-Device-Id: android-paired-1
X-Exchange-Scope-Version: 0.1.0-candidate.2
```

- **版本协商兼容现有手机**：省略 `X-Exchange-Scope-Version` 或传入 `0.1.0-candidate.1` 时，返回原 8 字段响应（兼容 `e2f5405`）；传入 `0.1.0-candidate.2` 时，响应 `scope` 额外包含按设备严格单调递增、持久化在 `pairing.sqlite` 的 `grant_version`（格式 `gv-<12位hex>-<seq>`，纳入 `scope_sha256`）；未知版本返回 `400 unsupported_scope_version`。
- **业务请求携带本次核对的授权版本（`X-Exchange-Grant-Version`）**：新版手机可在全部 6 类业务入口（`POST /exchange/expense-create`、`POST /exchange/receipt-lookup`、`GET /exchange/expense-snapshot`、`GET /exchange/itinerary-snapshot`、`POST /exchange/expense-patch/pull`、`POST /exchange/expense-patch/confirm`）携带 `X-Exchange-Grant-Version: <grant_version>`，无需修改冻结 0.1.0 命令／查询／回执 JSON 原字节。
  - 服务端对同一 `state_dir` 启用跨进程排他单实例文件锁（`server.lock`），防止重复启动干扰运行中服务；并对同一 `paired_device_id` 使用事务绑定租约（`_DeviceExchangeGate`），将全部 `/exchange/*` 业务执行与改绑／撤权／权限变更严格线性化——租约仅在异步业务事务实际 `COMMIT` 或 `ROLLBACK` 后释放（即使 HTTP 等待超时返回 `504 exchange_timeout` 也不提前放行改绑／撤权；控制面等待超时返回 `503 device_exchange_busy`）。停服时严格按顺序执行：先停止 LAN／控制监听接收新请求 → 等待已受理的业务事务与授权变更自然完成，超时仍阻塞的业务任务显式取消并按真实事务状态区分任务取消与回滚（`cancelled_tasks`、`cancelled_rolled_back` / `rolled_back_transactions`、`cancelled_after_commit`）→ 关闭异步事件循环 → 最后释放 `server.lock`；若清理未完成则不提前释放锁，再次调用 `stop()` 仍返回真实状态并继续重试。管理器 `LanSyncManager.stop()` 等待原进程退出且 `server.lock` 释放；等待超时（尤其 Windows 端不调用硬杀 `TerminateProcess`）会保留仍在清理的原进程并明确提示停服尚未完成、允许稍后重试。
  - 统一错误优先级：认证（`401`）→ 撤权（`403 device_revoked`）→ 未启用交换（`503 exchange_not_enabled`，优先于版本头格式检查，覆盖全部 7 个 `/exchange/*` 入口）→ 版本头格式无效（`400 unsupported_scope_version` / `400 invalid_grant_version`）→ 授权与版本校验（`403 exchange_not_authorized` / `409 grant_version_mismatch`）。
  - 核对后立即改绑（含 **A → B → A**）或权限变更时，旧版本立即返回 `409 {"ok":false,"error":"grant_version_mismatch"}`（零读取、零写入、零队列推进）；立即撤权返回 `403 device_revoked`；单纯旅行或分支改名、管理页仅切换目标选择及服务重启均保持 `grant_version` 不变；省略该头的旧手机继续按原协议运行。
- 失败闭合（响应体均不含 `scope` 且绝不泄露其他旅行信息）：未认证 `401 unauthorized`；已配对未授权 `403 exchange_not_authorized`；已撤销设备 `403 device_revoked`；已授权旅行／分支被删除 `404 target_not_found`；已授权旅行已归档或分支无有效版本 `409 target_unavailable`；未启用隔离旅行交换 `503 exchange_not_enabled`。

## 3. 复跑命令

### Linux / WSL

```sh
# 1. 自动化回归（配对双方确认、重开重连、撤销、错证书指纹、控制面隔离）
backend/.venv/bin/python -m unittest desktop.tests.test_lan_pairing -v

# 2. 前台手动启停示例（独立临时目录）
backend/.venv/bin/python -m desktop.lan_pairing serve \
  --state-dir /tmp/travelflow-lan-proto --bind 127.0.0.1 --port 0 --open-pairing
# 另一终端批准、撤销或停止：
backend/.venv/bin/python -m desktop.lan_pairing status --state-dir /tmp/travelflow-lan-proto
backend/.venv/bin/python -m desktop.lan_pairing approve --state-dir /tmp/travelflow-lan-proto --request-id <id> --sas-code <6位>
backend/.venv/bin/python -m desktop.lan_pairing revoke --state-dir /tmp/travelflow-lan-proto --device-id <device_id>
backend/.venv/bin/python -m desktop.lan_pairing stop --state-dir /tmp/travelflow-lan-proto
```

### Windows 原生（Python 3.12+ 与 Git OpenSSL）

```powershell
python -m unittest desktop.tests.test_lan_pairing -v
python -m desktop.lan_pairing serve --state-dir "$env:TEMP\travelflow-lan-proto" --bind 10.226.92.198 --port 0 --open-pairing
```

## 4. Windows 原生与 WSL 实测可达性记录（2026-11-25）

本机网络环境观察：Windows 原生存在无线网卡 `WLAN`（`10.226.92.198`）、WSL 虚拟桥 `vEthernet (WSL (Hyper-V firewall))`（`172.20.16.1`）以及代理虚拟网卡 `Meta`（`198.18.0.1`）；WSL2 内部存在 `lo`（`127.0.0.1`）与 `eth0`（`172.20.31.170/20`）。

| 服务端运行环境 | 绑定地址（示例端口） | 测试对端与连接类别 | 实测结果 | 边界说明 |
| --- | --- | --- | --- | --- |
| WSL2 (Python 3.13.13 / OpenSSL 3.5.6) | `127.0.0.1:45895` | WSL 本机回环；Windows 原生本机回环 | 均 `HTTP 200`（证书指纹校验通过） | **仅本机回环**（WSL localhost 转发），不可供局域网手机连接 |
| WSL2 (Python 3.13.13 / OpenSSL 3.5.6) | `172.20.31.170:44291` | WSL 自测；Windows 原生跨虚拟网卡访问 | 均 `HTTP 200`（证书指纹校验通过） | **同机 Hyper-V 私有子网**，物理 Wi-Fi 手机默认不可直达（需 Windows 端口转发或镜像网络） |
| Windows 原生 (Python 3.12.10 / OpenSSL 3.0.16) | `127.0.0.1:9950` | Windows 本机回环；WSL 访问 `127.0.0.1` | Windows `HTTP 200`；WSL `ConnectionRefusedError` | **仅本机回环**，WSL 的 `127.0.0.1` 指向 WSL 自身 |
| Windows 原生 (Python 3.12.10 / OpenSSL 3.0.16) | `172.20.16.1:9956` | Windows 自测；WSL 跨虚拟桥访问 | 均 `HTTP 200`（证书指纹校验通过） | **同机 WSL 桥接地址**，不面向物理局域网 |
| Windows 原生 (Python 3.12.10 / OpenSSL 3.0.16) | `10.226.92.198:9953` | Windows 自测；WSL 跨虚拟网卡访问物理 WLAN IP | 均 `HTTP 200`（证书指纹校验通过） | **物理 WLAN 地址（同机实测通过）**；**真实跨设备 Android 手机同 Wi-Fi / 热点连接、Windows 防火墙入站放行及 `Meta` 代理共存尚未在本轮实测** |

自动化单元测试实测：
- WSL2（Python 3.13.13 / OpenSSL 3.5.6）：`test_lan_pairing` 通过（1/1，0.62s）。
- Windows 原生（Python 3.12.10 / OpenSSL 3.0.16）：`test_lan_pairing` 通过（1/1，0.99s）。

未覆盖项：真实 Android 手机经同 Wi-Fi／热点连接 `10.226.92.198`、Windows 防火墙入站弹窗实测、异地网络与 VPN／代理共存、以及 Android 真实业务命令经此通道投递和反向更正。

## 5. Windows 原生业务服务端实测与 Android 下一轮联调入口（2026-11-26）

### 5.1 实测环境与网络／防火墙观察

- **服务端环境**：Windows 原生 `CPython 3.13.16`（由 Windows `uv` 在隔离目录 `%TEMP%\travelflow-win-py313-venv` 按 `backend/uv.lock` 冻结同步，不修改 WSL `backend/.venv` 或个人库），TLS 证书由 `C:\Program Files\Git\usr\bin\openssl.exe` 生成；业务库与配对状态均位于 Windows NTFS 隔离临时目录（`%TEMP%\travelflow-win-e2e-*`）。
- **本机网卡与配置文件**：
  - `Loopback Pseudo-Interface 1`：`127.0.0.1/8`
  - `vEthernet (WSL (Hyper-V firewall))`：`172.20.16.1/20`
  - `WLAN`：`10.226.92.198/24`（`NetworkCategory = Public`）
  - `Meta`：`198.18.0.1/30`（`NetworkCategory = Public`）
  - WSL2 `eth0`：`172.20.31.170/20`（默认网关 `172.20.16.1`）
- **防火墙与端口约束（只读核查，未修改系统防火墙策略）**：
  - Windows Defender Firewall 的 `Domain` / `Private` / `Public` 三档均开启且 `DefaultInboundAction = NotConfigured`（默认拦截未放行入站），Hyper-V 防火墙 `DefaultInboundAction = Block`。
  - **新解释器首次非回环绑定拦截**：`uv` 虚拟环境实际执行的是底层 `C:\Users\<user>\AppData\Roaming\uv\python\cpython-3.13.16-windows-x86_64-none\python.exe`。该新路径最初没有任何入站放行规则，首次绑定 `172.20.16.1` 时，同机 Windows 客户端可达（`HTTP 200`），而跨虚拟网卡的 WSL2 客户端（`172.20.31.170`）连接超时（`TimeoutError`）；当 Windows Defender Firewall 为该 `cpython-3.13.16` 解释器建立 `Public` TCP/UDP `Allow` 规则后，WSL2 访问 `10.226.92.198` 与 `172.20.16.1` 均稳定返回 `HTTP 200`（`127.0.0.1` 仍仅限 Windows 本机回环，WSL 访问返回 `ConnectionRefusedError`）。
  - **Android 联调注意事项**：
    1. 若物理 Wi-Fi／热点在 Windows 中处于 `Private` 网络配置而防火墙仅放行了 `Public`（或首次启动尚未在安全警报中允许当前 `python.exe`），物理手机连向 WLAN IP 将超时；须确认目标网络类型对应的 `python.exe` 入站已放行。
    2. Windows 存在系统 TCP 排除端口范围（可通过只读命令 `netsh interface ipv4 show excludedportrange protocol=tcp` 查看，本机含 `6025-6124`、`9819-9918`、`11115-11214`、`50000-50059` 等）；优先使用 `--port 0` 由系统分配空闲端口，如需固定端口须避开排除区间。
    3. 仅当模拟器运行在 Windows 宿主时，Android 模拟器若通过 `10.0.2.2` 访问宿主 Windows 回环，服务端须绑定 `--bind 127.0.0.1 --san-ip 10.0.2.2`，首次生成的证书需包含 `IP:10.0.2.2`，手机使用的配对地址也应为 `10.0.2.2`。当前 API 35 模拟器在 WSL 中运行，本轮 Android 联调应使用从该模拟器可达的 Windows 网卡 IPv4，并将服务绑定到同一地址。

### 5.2 已验证的完整业务往返与重启核对

通过 [test_windows_native_exchange.py](../../../backend/tests/test_windows_native_exchange.py) 复用现有 CLI 入口完成两条真实路径的端到端验收：

| 路径 | 客户端位置与网络路径 | 服务端绑定 | 实测结果 |
| --- | --- | --- | --- |
| 路径 1（跨虚拟网卡到 WLAN IP） | WSL2 `172.20.31.170` → Windows `WLAN 10.226.92.198:<随机端口>` | Windows 原生 Python 3.13.16 前台服务 | `PASSED`（26.45s） |
| 路径 2（Windows 本机回环） | Windows 原生 Python 3.13.16 → Windows `127.0.0.1:<随机端口>` | Windows 原生 Python 3.13.16 前台服务 | `PASSED`（29.57s） |

两条路径均在隔离目录实测通过以下完整序列：
1. Windows 原生 `exchange_trip_handoff.py init-trip` 初始化虚构旅行库并写入 `context.json`。
2. Windows 原生 `python -m desktop.lan_pairing serve --trip-db ... --open-pairing` 前台启动，客户端以固定证书指纹完成 `/health`（`exchange_enabled: true`）、`/pair/request` → Windows CLI `approve` → `/pair/complete` → Windows CLI `bind-exchange`。
3. 客户端经配对 HTTPS 提交 0.1.0 `expense.create`（`1723` 分，`https-win-metro-1`）获得桌面确认版本 `R1`。
4. Windows 原生 `exchange_trip_handoff.py edit-expense` 经真实 FastAPI `PUT /api/versions/{R1}/expenses/{id}` 将金额改为 `21.50` 元，推进桌面版本至 `R2` 并入队反向更正。
5. 客户端经 `POST /exchange/expense-patch/pull` 领取原命令字节，由移动参考接收器应用得到 `m-rev-2` 回执并经 `POST /exchange/expense-patch/confirm` 原子确认（重复确认返回 `already_confirmed: true`）。
6. Windows 原生 CLI `stop` 停机后，以同一 `--state-dir` 与 `--trip-db` 重新前台启动 `serve`，核对：
   - **证书身份**：重启前后 `cert_sha256` 完全一致；
   - **重连与待发队列**：`status` 返回 `lan_host`、`lan_port`、`cert_sha256`、`exchange_enabled: true` 与活跃授权；已配对客户端重连 `GET /trip/fictional` 返回 `200`、`POST /exchange/expense-patch/pull` 返回 `[]`；
   - **账本与确认版本**：Windows 原生 `inspect-trip` 与 `outbound-status` 均以 UTF-8 正常读回 2 笔消费（`"虚构午餐"` `8635` 分 + `"机场快轨"` `2150` 分 = `10785` 分）、分支头 `R2`、原分叉 0 笔消费、`pending_count == 0`、`confirmed_count == 1`、`confirmed_mobile_revision_id == "m-rev-2"`。

本轮额外修复了 Windows 原生控制台默认 `gb2312` 导致 CLI JSON 中文乱码的问题（`lan_pairing.py` 与 `exchange_trip_handoff.py` 入口自动切换 UTF-8 stdio，`_write_exclusive_bytes` 增加 `O_BINARY`），并为 `status` / `open-pairing` 补齐 `lan_host` 与 `lan_port` 字段。

未覆盖项：真实 Android APK（模拟器或物理手机）直连 Windows 原生服务、物理手机经同 Wi-Fi／热点连接 `10.226.92.198`、以及物理手机与 `Meta` 代理共存。

### 5.3 Android 下一轮可直接使用的 Windows 启动命令与配对信息获取方式

以下全部在 Windows PowerShell 中执行（仓库目录 `<WIN_REPO>` 例如 `\\wsl.localhost\Arch\home\wqwt\code\TravelFlow-AI` 或本地 Windows 检出目录）：

```powershell
# 1. 准备隔离的 Windows 原生 Python 3.13 后端虚拟环境（不改动 WSL backend/.venv）
$winVenv = "$env:TEMP\travelflow-win-py313-venv"
$env:UV_PROJECT_ENVIRONMENT = $winVenv
uv sync --frozen --python 3.13 --directory "<WIN_REPO>\backend"
$winPy = "$winVenv\Scripts\python.exe"

# 2. 在独立隔离目录初始化虚构旅行副本与业务上下文（context.json）
$workDir = "$env:TEMP\travelflow-win-android-handoff"
Set-Location "<WIN_REPO>"
& $winPy backend\scripts\exchange_trip_handoff.py init-trip `
  --work-dir "$workDir\trip" `
  --context-out "$workDir\context.json"
Get-Content -Raw -Encoding UTF8 "$workDir\context.json"

# 3. 前台启动 Windows 原生 HTTPS 业务服务并开启一次性配对会话
#   - 物理 Android 同 Wi-Fi / 热点：将 <WIN_LAN_IP> 替换为当前 WLAN IPv4（如 10.226.92.198）
& $winPy -m desktop.lan_pairing serve `
  --state-dir "$workDir\pairing-state" `
  --bind <WIN_LAN_IP> `
  --port 0 `
  --trip-db "$workDir\trip\travel.sqlite" `
  --open-pairing

#   - 若改用 Windows 本机 Android 模拟器（经 10.0.2.2 访问宿主回环）：
# & $winPy -m desktop.lan_pairing serve `
#   --state-dir "$workDir\pairing-state" `
#   --bind 127.0.0.1 `
#   --san-ip 10.0.2.2 `
#   --port 0 `
#   --trip-db "$workDir\trip\travel.sqlite" `
#   --open-pairing
```

**配对信息获取方式（安全边界：严禁将 `pairing-state\control.json` 或 `control_token` 交给手机）**：
1. **启动即取**：`serve --open-pairing` 启动后会在前台标准输出打印一行 UTF-8 JSON，直接包含手机配对所需的全部带外信息：`lan_host`、`lan_port`、`cert_sha256`、`pairing_session.pairing_session_id`、`pairing_session.pairing_code`、`pairing_session.expires_at`；业务上下文（`dataset_id`、`travel_id`、`branch_id`、`current_revision_id`）从 `$workDir\context.json` 读取。
2. **过期后重开配对或随时查询监听地址与待审请求**（另一 PowerShell 窗口执行，先设置相同的 $winPy、$workDir 和仓库工作目录）：

```powershell
# 重新开启一次性配对会话（返回 lan_host、lan_port、cert_sha256、pairing_session_id、pairing_code）
& $winPy -m desktop.lan_pairing open-pairing --state-dir "$workDir\pairing-state"

# 查看当前监听地址、证书指纹、待批准请求（含 request_id 与 6 位 sas_code）及已配对设备
& $winPy -m desktop.lan_pairing status --state-dir "$workDir\pairing-state"

# 核对手机屏幕 6 位 SAS 码后批准配对
& $winPy -m desktop.lan_pairing approve `
  --state-dir "$workDir\pairing-state" `
  --request-id <REQUEST_ID> `
  --sas-code <6位SAS码>

# 手机完成 /pair/complete 后，绑定其业务身份与隔离旅行分支
& $winPy -m desktop.lan_pairing bind-exchange `
  --state-dir "$workDir\pairing-state" `
  --device-id <ANDROID_PAIRED_DEVICE_ID> `
  --dataset-id p3-d1-handoff-dataset `
  --source-device-id <ANDROID_BUSINESS_DEVICE_ID> `
  --travel-id 92ba6a148a17 `
  --branch-id f4f921d01f4e

# 手机新增消费入账（版本 R1）后，桌面执行金额更正（如改为 21.50 元）
& $winPy backend\scripts\exchange_trip_handoff.py edit-expense `
  --database "$workDir\trip\travel.sqlite" `
  --version-id <R1> `
  --expense-id <EXPENSE_ID> `
  --amount 21.50

# 停机前记录地址和端口。重跑步骤 3 时沿用同一状态目录、数据库和绑定地址，
# 以原 lan_port 替换 --port 0，并去掉 --open-pairing，使手机保存的端点继续可用。
$endpoint = (& $winPy -m desktop.lan_pairing status --state-dir "$workDir\pairing-state") | ConvertFrom-Json
$endpoint | Select-Object lan_host, lan_port
& $winPy -m desktop.lan_pairing stop --state-dir "$workDir\pairing-state"

# 重启或结束后核对桌面账本、版本链与待发队列
& $winPy backend\scripts\exchange_trip_handoff.py inspect-trip `
  --database "$workDir\trip\travel.sqlite" `
  --branch-id f4f921d01f4e `
  --fork-branch-id 80a581ac74f9
& $winPy backend\scripts\exchange_trip_handoff.py outbound-status `
  --database "$workDir\trip\travel.sqlite"
```

### 5.4 自动化复跑命令

```sh
# 从 WSL 驱动真实 Windows 原生 Python 3.13 前台服务（跨虚拟网卡连向 Windows WLAN IP）
TRAVELFLOW_WINDOWS_BACKEND_PYTHON=/mnt/c/Users/<user>/AppData/Local/Temp/travelflow-win-py313-venv/Scripts/python.exe \
TRAVELFLOW_WINDOWS_BIND_HOST=10.226.92.198 \
bash -c 'cd backend && .venv/bin/pytest -v tests/test_windows_native_exchange.py'
```

```powershell
# 直接在 Windows 原生 Python 3.13 环境运行（默认连向 127.0.0.1，可设 $env:TRAVELFLOW_WINDOWS_BIND_HOST 覆盖）
Set-Location "<WIN_REPO>\backend"
& "$env:TEMP\travelflow-win-py313-venv\Scripts\python.exe" -m pytest -v tests\test_windows_native_exchange.py
```

## 6. 桌面可视管理界面接入（2026-11-27）

现有本机可视管理入口（[console.py](../../../desktop/console.py)、[lan_sync.py](../../../desktop/lan_sync.py)、[index.html](../../../desktop/ui/index.html)、[console.js](../../../desktop/ui/console.js)）已接入隔离测试旅行的同步服务管理，管理 API 升级至 `CONSOLE_VERSION = 11`（新增隔离副本目标旅行／分支选择与授权前目标预览；升级前需先通过原管理页或 `python -m desktop console-stop` 停止旧版管理器）。

### 6.1 隔离与安全边界

- **独立隔离目录**：全部同步状态位于 `<管理状态目录>/lan-sync/`，首次启动时复用 `backend/scripts/exchange_trip_handoff.py init-trip` 初始化独立虚构测试旅行副本（`北京三日游`，`trip/travel.sqlite` 与 `context.json`），配对状态保存在 `pairing-state/`（`server.crt`、`server.key`、`pairing.sqlite`），不打开个人数据库或 `.env`。
- **复用既有控制面**：管理器仅通过 `127.0.0.1` 回环调用 `desktop.lan_pairing` 原有 `/control/*` 接口（`status`、`pairing/open`、`pairing/approve`、`pairing/reject`、`devices/bind-exchange`、`devices/snapshot-permission`、`devices/itinerary-snapshot-permission`、`devices/revoke`、`stop`）；`pairing-state/control.json` 中的 `control_token` 与 `control_port` 严禁进入 `/api/state` 或页面配对 JSON。
- **后端解释器定位**：优先读取 `TRAVELFLOW_SYNC_PYTHON`，其次依次查找 `backend/.venv-desktop-<mode>` 与 `backend/.venv` 中的后端 Python 3.13+ 解释器。

### 6.2 界面操作流程（无需手工拼 JSON 或执行配对 CLI）

1. 在管理页「手机同步服务（隔离测试旅行）」区确认监听地址（默认自动检测本机 IPv4，可选填附加证书 SAN IP 如模拟器 `10.0.2.2`）与端口（首次填 `0` 由系统分配空闲端口并自动持久化保存，后续服务重启与管理器重开默认沿用该实际端口；若原端口被其他进程占用，页面将明确提示端口冲突，可释放端口或改填新端口）。点击 **「启动同步服务」**。
2. 服务启动后页面直接展示 **「手机可直接使用的配对资料」**（含地址、端口、6 位配对码、会话 ID、证书指纹 `cert_sha256`、有效期与一键复制的完整配对 JSON；过期后可点击 **「生成新配对资料」**）。
3. 手机发起配对后，页面「待核对的配对请求」区自动展示设备名称、配对设备 ID 与 6 位核对短码，核对一致后点击 **「核对短码并批准」**（或 **「拒绝」**）。
4. 手机领取凭据后，设备出现在「已配对设备与旅行授权」区并标为 **「活跃 · 未授权旅行」**；此时提交消费、查询回执或领取更正均被拒绝（`403 exchange_not_authorized`）。
5. **区分配对 ID 与业务来源 ID**：卡片分别展示 `配对设备 ID（device_id）` 与 `业务来源设备 ID（operation.source_device_id）`，未授权时业务来源 ID 输入框保持留空（不默认沿用配对 ID）且「授权隔离旅行」按钮禁用；下方提供可核对的业务来源 ID 候选（该已配对设备最近一次被拒试连上报的 `operation.source_device_id`、本旅行已有账本回执来源、`context.json` 默认测试来源，点击「核对并填入」仅填入输入框）。确认无误后点击 **「授权隔离旅行」** 单独授权，状态变为 **「活跃 · 已授权隔离旅行」**，手机即可读写隔离旅行账本并在管理页实时看到消费笔数与实付总额更新。
6. 点击 **「撤销设备」** 立即撤权并移除旅行授权（设备立即收到 `403 device_revoked`）；点击 **「停止同步服务」** 或退出重开管理器后，证书指纹、已保存监听端口、已撤销／活跃状态、授权记录与隔离账本均持久保留。

### 6.3 实测记录与复跑命令

- **实际 Windows 原生浏览器界面 + 参考 HTTPS 客户端实测**：在 Windows 原生 Python 3.13.16 启动真实 `desktop.console`（`mode = windows-native`），使用真实 Microsoft Edge（Playwright）操作页面完成：
  - 首次以端口 `0` 启动同步服务，页面 `#sync-port` 自动更新并持久保存实际端口，从页面读取配对 JSON（不含 `control_token`）；
  - 使用配对 ID（`edge-paired-alpha`）与业务来源 ID（`edge-biz-omega-7`）不同的设备完成配对，核实界面中业务来源 ID 输入框默认留空且授权按钮禁用；
  - 授权前参考客户端发起 `expense-create`/`receipt-lookup`/`expense-patch/pull` 均返回 `403 exchange_not_authorized`，界面自动展示该设备最近试连上报的 `edge-biz-omega-7`，点击「核对并填入」并点击「授权隔离旅行」后，提交 `1723` 分消费成功且页面账本更新为 `103.58 元（10358 分）`；
  - 停止服务后人为占用原端口，界面点击启动明确提示端口已被占用；释放占用后重启服务及关闭重开整个管理器均复用同一实际端口与证书指纹，已配对参考客户端仅凭首次保存的地址、端口、证书与凭据查回原回执；
  - 界面撤销设备后立即返回 `403 device_revoked`，再次关闭重开管理器后仍保持已撤销状态与原账本（零页面异常）。
- **自动化回归复跑**：

```sh
# JS 管理页状态与断连回归
node --test scripts/desktop-console.test.mjs

# 桌面管理控制台全链路回归（含单旅与双旅多分支选旅隔离，Linux / WSL）
TRAVELFLOW_SYNC_PYTHON=backend/.venv/bin/python python3 -m unittest desktop.tests.test_console -v
```

```powershell
# Windows 原生 Python 3.13 控制台全链路回归
$env:TRAVELFLOW_SYNC_PYTHON = "$env:TEMP\travelflow-win-py313-venv\Scripts\python.exe"
& $env:TRAVELFLOW_SYNC_PYTHON -m unittest desktop.tests.test_console -v
```

## 7. 隔离副本多旅行／多分支选择与跨端兼容边界（2026-12-03）

### 7.1 各入口目标旅行／分支来源核对

| 环节 / 接口 | 目标 `(travel_id, branch_id)` 权威来源 | 切换管理页选旅或目标失效后的行为 |
| --- | --- | --- |
| 管理页「目标旅行与分支」与 `/api/sync-select-target` | 实时只读扫描隔离库 `sessions`（`archived = 0`）与 `branches`；所选目标持久化在 `sync-config.json`（`selected_travel_id`、`selected_branch_id`），未显式选择时沿用单旅 `context.json`（保留既有单旅联验路径） | 仅更新后续配对资料与待授权目标；立即失效指向旧目标的内存配对资料，**不修改 `pairing.sqlite` 中任何既有 `device_exchange_grants`**；若已选中旅行归档或分支不可用，不静默回退到其他旅行／分支，页面持久提示重新选择（重开管理器后仍保持该提示） |
| 配对资料 JSON（`bundle.trip`） | `LanSyncManager._build_pairing_bundle` 与 `snapshot()` 均严格保持 `1cb57ff` 可读的 **5 字段**（`title`、`dataset_id`、`travel_id`、`branch_id`、`current_revision_id`，不附带额外未知键）；桌面管理页在「配对目标」单独展示分支名称，不写入 `pairing_json` | 覆盖首次启动、点击「生成新配对资料」与页面复制全链路；目标失效（归档／分支不可用）时立即清除旧配对资料、重启服务不自动生成替代目标配对资料、拒绝 `/api/sync-open-pairing` |
| 桌面设备授权（`/api/sync-authorize` → `/control/devices/bind-exchange`） | 显式校验所选 `(travel_id, branch_id)` 存在于隔离库且未归档后写入 `device_exchange_grants`；管理页授权前明示目标旅行名称、分支名称与 ID | 若设备原已授权其他旅行／分支，页面显式提示「旧授权不会自动转移」且按钮变为「改绑至当前目标」，改绑时快照／行程读取权限默认重置为关闭；若当前已选中目标归档或不可用，**拒绝缺少明确目标的授权请求**，同时完整保留既有授权与待发队列 |
| `POST /exchange/expense-create` 与 `POST /exchange/receipt-lookup` | 仅取服务端 `device_exchange_grants` 绑定的 `(travel_id, branch_id)` 构造 `ExchangeReceiveScope` | 发往其他旅行／分支的旧待发或越权请求一律返回 `403 unauthorized`，零写入且不泄露原旅行回执 |
| `POST /exchange/expense-patch/pull` 与 `/confirm` | 仅按服务端 `device_exchange_grants` 的 `(dataset_id, travel_id, branch_id)` 过滤并校验原新增归属 | 原旅行未确认的待发更正绝不会被另一旅行／分支的授权领取或确认；选旅失效或重开管理器后，既有可用授权的待发更正仍保持完整可领 |
| `GET /exchange/expense-snapshot` 与 `GET /exchange/itinerary-snapshot` | 仅取服务端 `device_exchange_grants` 绑定的 `(travel_id, branch_id)` 与各自独立权限位，拒绝查询参数（`404`） | 手机只能读取当前授权命中的单一旅行分支，其他旅行／分支数据零混入 |
| `GET /exchange/scope`（候选 `0.1.0-candidate.1`） | 仅取服务端 `device_exchange_grants` 绑定的权威 `(dataset_id, travel_id, branch_id, source_device_id)`、4 项布尔权限及只读事务内的 `travel_title` / `branch_title`，拒绝查询参数（`404`） | 切换管理页选旅不改变旧设备查询结果；显式改绑后反映新目标；无授权、撤权或目标归档／删除均失败闭合且零泄露其他旅行信息 |
| `GET /trip/fictional`（早期纯配对原型接口） | 固定读取 `desktop/tests/fixtures/d1/expected.json`（保留既有配对单元测试兼容，不用于业务交换） | 不随选旅改变 |

### 7.2 跨端兼容边界、当前手机限制与新版手机目标核对方案

- **默认单旅路径向后兼容（`1cb57ff` 与冻结契约）**：
  1. 既有冻结包（`travelflow.expense-create 0.1.0`）与两类快照候选（`expense-snapshot-candidate`、`itinerary-day-snapshot-candidate`）字节零变更。
  2. 默认 `init-trip` 与管理页首次启动仍初始化单趟 `北京三日游 / 主方案`，且 `bundle.trip` 在首次启动、重新生成与页面复制（`pairing_json`）全链路严格保持 `1cb57ff` 可读的五字段（`title`、`dataset_id`、`travel_id`、`branch_id`、`current_revision_id`）。
  3. 双旅多分支隔离样例通过显式 `exchange_trip_handoff.py init-trip --with-second-trip` 或 `add-second-fictional-trip --database <隔离库>` 生成，不触碰日常库。
- **当前手机（`1cb57ff`）对非默认旅行／分支的限制**：
  1. **严格五字段解析**：`1cb57ff` 仅按既有五字段解析 `bundle.trip`，若向配对 JSON 新增未知字段（如 `branch_title`）会被拒绝。
  2. **仅支持默认隔离单旅目标**：当前 Android 试用版（`1cb57ff`）本机按单旅固定绑定默认隔离旅行（`p3-d1-handoff-dataset` / `92ba6a148a17` / `f4f921d01f4e`），不支持直接配对或切换至非默认旅行或非默认分支；当服务端返回异旅行／异分支快照时主动拒绝覆盖缓存。
  3. **缺少分支名称展示与权威作用域回查**：配对确认页仅可见 5 字段中的 `title` 与 ID，无法展示人类可读分支名，也无法在桌面端改绑目标后主动查询服务端当前授权作用域。
- **新版手机核对目标的建议方案（供跨端下一阶段评审）**：
  1. **配对阶段目标确认（协议显式演进）**：新版手机先放宽或升级配对资料版本（例如在下一版配对协议 `travelflow-lan-pairing/1` 中引入可选 `branch_title` 与 `target_display_label`，旧版默认单旅仍保持当前五字段不变）；手机导入配对资料后、调用 `/pair/request` 前，向用户明示旅行名称、分支名称及 `(dataset_id, travel_id, branch_id)` 摘要，不再硬编码默认 D1 ID。
  2. **授权后服务端权威作用域核对**：桌面端可新增需已配对凭据鉴权（`Authorization` + `X-Device-Id`）的只读接口 `GET /exchange/scope`，返回当前 `device_exchange_grants` 绑定的权威 `(dataset_id, travel_id, travel_title, branch_id, branch_title)` 与 4 项独立权限位（`can_write`、`can_lookup_receipt`、`can_read_expense_snapshot`、`can_read_itinerary_snapshot`）；新版手机在首次拉取快照、恢复重连或发现 `403 unauthorized` 时调用该接口核对服务端权威目标与本机绑定是否一致，若不一致则禁止静默覆盖缓存并引导用户确认切换或重新配对。
  3. **多旅本地数据与待发队列隔离**：新版手机若支持切换或管理多趟旅行，须按 `(dataset_id, travel_id, branch_id)` 分桶持久化消费缓存、行程缓存与待发操作队列；禁止把旧目标的未送达命令发往新目标，并在收到目标切换提示时显式保留而非静默丢弃旧目标本地记录。
  4. **日常个人旅行库边界**：日常个人旅行库接入仍不在本阶段范围内，须单独评审备份恢复与误选防护后再开放。

## 8. 从桌面正常旅行页面打开同一份隔离同步库（2026-12-05）

### 8.1 既有数据库核对

| 入口 | 实际打开的数据库 | 备注 |
| --- | --- | --- |
| 局域网同步服务（`desktop/lan_sync.py` → `desktop/lan_pairing.py`） | `<state_dir>/lan-sync/trip/travel.sqlite` | 首次启动由 `exchange_trip_handoff.py init-trip` 初始化虚构隔离库，WAL 模式 + `BEGIN IMMEDIATE` |
| 隔离体验（`application-qa`，`desktop/application.py` + `desktop/backend.py`） | 默认 `<state_dir>/qa/qa.sqlite`；现支持同一管理目录下的 `<state_dir>/lan-sync/trip/travel.sqlite` | 使用固定 `<state_dir>/qa/qa.env` 与空外部密钥（不触碰个人 `.env`）；同步库沿用 `init-trip` 的库标识、必要表和元信息校验。`is_allowed_qa_database` 仅放行 `qa/` 目录内库与同管理目录下已初始化且非符号链接的 `lan-sync/trip/travel.sqlite`，任意外部库与符号链接仍拒绝 |
| 真实应用（`application`） | 用户显式 `--env-file` / `--database` 指定的库 | 不受隔离同步入口改写 |
| 正常旅行页面（`frontend/app/chat/[sessionId]/page.tsx`） | 经 `application-qa` 后端读取当前打开库 | 原生支持 `/chat/<travel_id>?branch=<branch_id>` 直达所选分支，`TravelLedger` / `BudgetPanel` 保存金额更正直走 `PUT /api/versions/{version_id}/expenses/{expense_id}` 并自动原子入队 `exchange_outbound_operations` |

### 8.2 管理页入口与保护

- 管理页在同步区明确显示 `隔离同步数据库`（`sync.trip_db`），与上方运行状态的 `实际打开的数据`（来自后端实时 `PRAGMA database_list`）可直接对照。
- **未启动旅行助手时**：点击「在隔离体验中填入并预览此库」自动填入 `profile = application-qa`、`database = <state_dir>/lan-sync/trip/travel.sqlite` 并复用既有 `/api/inspect` → 人工勾选确认 → `/api/start` 路径启动；启动时将选择持久化到 `preferences.json`，关闭重开管理器后仍保留该数据来源。
- **已运行同一隔离同步库且就绪时**：管理页显示直达链接「在旅行页面打开「<旅行名> / <分支名>」」（`/chat/<travel_id>?branch=<branch_id>`），随管理页切换目标旅行／分支即时更新；目标归档或不可用时隐藏链接。
- **已有实例打开其他数据库时**：管理页禁用一键填入并隐藏打开链接，以告警明确列出当前打开库与隔离同步库、说明**已保留原实例**；后端 `Console.launch` 同样拒绝切换并保留原运行实例与配置，须先点击「停止旅行助手」后再切换。

### 8.3 管理页更正状态

管理页按选中旅行分支汇总更正，最多展示 40 条明细，优先显示未确认记录。「授权有效可发」表示手机连接后有权领取或确认；手机是否正在联网由手机端核对。关闭写权限、改绑分支、撤销设备或旧记录无法确认归属时，账目与历史仍保留。

本地控制端以 `GET /control/health` 核对服务存活，`GET /control/status` 返回汇总。读取明细使用 `GET /control/outbound-corrections?limit=40&offset=0`，单页最多 100 条，可用 `travel_id` 和 `branch_id` 筛选。业务授权需要服务已打开相应的业务库，以便检查旧记录的接收设备。

## 9. 正常应用原库的祖先追加联验入口

固定桌面 `426e5dfae8f29e67f7018c8d021a23bf14b299aa` 和[候选包](../../../contracts/expense-create-v0.2.0-candidate.2/SPEC.md)。在 Windows 原生的独立临时目录中用正常应用创建虚构旅行和非主分支，按[原库管理页](SYNC_SOURCE_ENTRY_ACCEPTANCE.md)预览、备份并启用同步。沿用[配对命令](#53-android-下一轮可直接使用的-windows-启动命令与配对信息获取方式)，将 `--trip-db` 指向已启用的临时原库，并同时传入 `--allow-source-sync --enable-expense-create-v020`。使用独立的配对状态目录。

用范围查询协商能力，持久化每笔首次投递的版本和原命令，并用同一操作键恢复。首次回执确认该笔已经入账时，另外保存前序更正与自身追加之间的版本关系。重开后核对在两笔新增之后仍可应用前序更正，且更正后的金额、两笔新增与确认状态均能从手机和原库实读。服务关闭候选能力时，旧版回执投影用于核实原操作，候选追加版本仍须经可核对的证据恢复。

2026-12-09 核对桌面 `be650a4` 与移动 `0b792fb` 的三组实跑输出及 APK 摘要 `7a9226c88936554a9100f8898f7fc83f57b7ae07c3d621e2a7e19546db9ec225`。Windows 原生与 API 35 模拟器覆盖按序确认、候选关闭后的 0.1.0 只读回执恢复，以及 409 保序冲突后留存待发。前两组最终桌面原库 4 笔、75.00 元，手机 3 笔、33.00 元，差额为该手机未授权读取的 42.00 元基线消费。两组均有 3 条桌面新增回执，其中联验新增两条，且双方待发为零。冲突组桌面维持 65.50 元及一条未发更正，手机维持 27.23 元及两条待发。复跑脚本与证据索引见[移动记录](https://github.com/wuqiuwangtian/TravelFlow-Mobile/blob/0b792fbfe69836012146bdc96f1b54f865d2f5ad/docs/internal/PROJECT_STATUS.md#新增消费候选二的版本持久化与保序往返)。

桌面原库同步管理页（`desktop.console` `CONSOLE_VERSION = 16`）现已接入「离线新增祖先追加候选（`0.2.0-candidate.2`）」显式开关（`/api/sync-v020-candidate`）：
- 仅在已显式启用的旅行助手原库数据源上允许开启，旧配置默认关闭，隔离测试旅行入口固定使用 `0.1.0`。
- 开启／关闭均要求同步服务确认停止（核对控制面健康、子进程与 `server.lock`）；服务启动时按配置传递 `--enable-expense-create-v020`，并通过 `/control/health` 与 `/control/status` 实报 `expense_create_v020_enabled`，管理页重开后可直接核对服务实际生效状态。
- 切换至另一原库或切回隔离入口时自动重置开关为关闭，不沿用上一个来源的启用状态；已有设备授权与快照权限保持原边界，关闭候选能力后沿用第 16 项 `0.1.0` 回执查询恢复历史入账。
- 开关操作同时提交页面所显示原库的数据集 ID。服务只接受与当前原库一致的请求，旧页面在切源后需刷新才能调整。
- 管理页联验请通过按钮开启与关闭，独立核对「服务实际生效状态」和 Android 范围响应。第 16 项测试观察器可继续记录请求及模拟丢回包，须停用它对候选启动参数的注入。

### 9.1 管理页开启与关闭的 Android 联验

2026-12-09 核对桌面 `1e713cb6373d9593ffd3851b45eadeeb3866b6f0` 与第 9 节同一 APK。运行日志为本机 `/tmp/travel-1e713-wlan.log`，临时驱动修改位于 `/tmp/travelflow-mobile-1e713.SWs9pY/scripts`。观察器只记录真实候选启动参数并按夹具中断回包。管理页开启和关闭前后的端口、证书指纹、授权与分支头一致，三次进程启动的候选参数依次缺省、存在、缺省。首跑因 Windows 绑定到已不可用的 IPv4 终止，改用当前 WLAN 地址后完成。

首笔新增提交前断线，原操作 ID 与命令 SHA-256 在重试中一致。次笔新增提交后丢回包，关闭候选能力后，冷开的手机以同一操作键和查询字节先收到候选 400，再收到 0.1.0 的 200，实读每笔各一份持久回执。两笔确认时手机仍为原已收桌面版本，先应用 17.23 元到 21.50 元的旧更正，再推进至追加结果版本；后续 6.50 元到 8.00 元更正正常确认。最终两端版本均为 `2c2fbaf3d70f`，手机 3 笔 33.00 元、桌面 4 笔 75.00 元、双方待发为零。差额来自原库 42.00 元基线消费，该手机未获快照读取授权。
