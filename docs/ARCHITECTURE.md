# 架构

当前真实实现，与 `apps/`、`packages/`、`web/` 的代码一一对应。行为变化必须先改这里，再改代码。

## 1. 系统边界

```
  企业微信（预约页面）
        │  HTTP 经 Clash 规则转发
        ▼
  mitmdump（由采集端托管，127.0.0.1:8080）
        │  捕获到的 Token 经本地回环 POST 投递
        ▼
┌──────────────────────────┐    WebSocket ws://<采集端>:8766/device   ┌──────────────────────────┐
│ 采集端 apps/collector     │ ◀────────────────────────────────────── │ 主服务 apps/server        │
│ 仅 Windows · 被动监听      │ ──────────────────────────────────────▶ │ 跨平台 · 主动拨号          │
│ 窗口刷新 · mitm 托管 · 上报 │   refresh_request / refresh_result      │ 页面 · 调度 · 预约 · 订单 │
└──────────────────────────┘                                        └──────────────────────────┘
                                                                         │ HTTP（curl_cffi）
                                                                         ▼
                                                            reservation.sustech.edu.cn
```

- **主服务**不导入任何 Windows 库，不启动、不感知 mitmdump；只知道"有一个采集端连接"。采集端地址存在 `config.toml` 的 `[device]`：首次启动时经 `tailscale status --json` 发现在线 Windows 设备并由用户确认后写入，之后由 `CollectorLink` 按该地址主动拨号。
- **采集端**是被动监听方：不导入主服务模块，只依赖 `packages/protocol`；不读主服务的 `config.toml`，不保存任何凭证，也不需要知道自身或主服务地址。设备通道监听 `0.0.0.0:8766`，访问控制由 Windows 防火墙与 Tailscale ACL 负责，采集端不做来源判断。
- 凭证只由采集端产生、由主服务持有（内存），不写入日志、前端状态或普通配置文件。

## 2. 目录与模块职责

```
apps/server/src/server/
├── app.py                 FastAPI 壳：HTTP 路由、SSE、静态页面、WebSocket 入口；main() 负责
│                          首次启动的 config.toml 初始化与 Collector 发现/确认；不含业务细节
├── listeners.py           回环与 Tailnet IPv4 绑定；按实际连接地址限制访问
├── engine.py              Engine 装配：运行时根节点、配置热重载、凭证存储、VidPool、
│                          CollectorLink、任务入口 control_job、生命周期与跨天重启、日志缓冲
├── operations.py          Operation（按 due_at 去重的时间壳）与 Operations：全局唯一的
│                          业务操作集合（Token / VID 池 / 场地查询 / 刷新 / 检漏扫描 /
│                          下单 / 订单刷新与取消），时间判断、统一鉴权入口、下单重试都在内部
├── device.py              CredentialStore（唯一凭证写入点）与 CollectorLink（唯一采集端连接）
├── diagnostics/snapshot.py 命令行诊断快照（运行态 + 采集端 + 可疑日志），不上传
├── structures/
│   ├── common.py          ReservationTarget
│   ├── config.py          User / AutoConfig / Config（用户意图）
│   ├── venue.py           Venue / Court / CourtAvailability / BookingRules（客观场地与预约规则）
│   ├── job.py             AutoPlan、AutoState / LeakState + LeakRound、VenueState、EventBus
│   ├── order.py           Order（服务端订单）与 OrderAttempt（一次下单的独立快照）
│   ├── settings.py        config.toml 解析（parse_config）、原子写入、整树替换、授权采集端
│   └── state.py           Runtime：Config / Venues / Scheduler / VenueState / token / EventBus 的根
├── tasks/
│   ├── task.py            Task 抽象基类：优先级、停止标记、run()、finish(reason)、等待结果
│   ├── scheduler.py       Scheduler：50ms 周期调度、优先级选择、执行权切换、任务快照
│   ├── auto.py            AutoTask：自动预约（计划快照 + 临界阶段 + 精确触发）
│   ├── watch.py           WatchTask：检漏模式（逐日期并发查询 + 发现即预约）
│   ├── action.py          ActionTask：一次性用户操作（刷新、下单、订单、Token、VID）
├── setup.py               由完整凭证查询场馆/场地并生成 config.toml（Engine 调用的普通业务模块）
├── utils/
│   ├── http.py            外部 HTTP 客户端、验证码、saveOrder 单次发送、订单接口单次发送、场馆/场地分页查询
│   ├── timefmt.py         时间格式与换算
│   └── fast_db.npz        验证码识别模型数据
└── ../../config.example.toml

apps/collector/src/collector/
├── app.py                 入口与运行态：Collector（唯一凭证、唯一 Server 连接、凭证上报、刷新应答）、日志
├── capture.py             Capture：托管 mitmdump 子进程与本机 HTTP 接收端，对外只有 start / stop
├── mitm_addon.py          mitmproxy 独立插件：过滤预约域名的响应，解析并投递 Token 或完整凭证
├── window.py              企业微信窗口刷新（pywin32 / pywinauto）与窗口线程管理，对外只有 refresh()
└── settings.py            固定端口与数据目录、投递地址与超时（采集端不需要配置文件）

packages/protocol/src/protocol/messages.py   两端共享的消息与数据结构
web/src/                                     React 前端：SSE 唯一实时源，请求体携带 venue
```

依赖方向单向：`app.py → engine.py → tasks/* → operations.py → utils/*`，即 `Engine → Scheduler → Task → Operations → Utils`。`Task` 不依赖 Scheduler，也不调用 Scheduler 的内部方法：它只按优先级与自己的业务阶段安排 Operation。`structures/state.py` 依赖 `tasks/scheduler.py`（`Scheduler` 是运行态根的一支），`tasks/task.py` 不导入 `operations.py`（`ops` 由具体任务使用，避免环形导入）；其余结构模块不依赖任务模块。模块依赖无环。

## 3. 数据归属树

```
Runtime（state.py）
├── Config            用户意图：User、每个场馆的 offset_days 与 AutoConfig（目标场地、时段、触发时刻、跨天开关）
├── Venues            客观事实：每场馆的 Venue（id、名称、BookingRules）与 Courts（编号、服务端 ID、可用时段）
├── Scheduler         任务运行态：tasks（注册顺序）、current（正在执行的任务）、history
├── VenueState        每场馆的自动预约与检漏进度
├── Orders            Operations 持有：本地订单列表（手动刷新或下单成功登记）与唯一的 current_order（在途 OrderAttempt）
├── token             会话凭证（内存）
└── EventBus          SSE 事件序号与订阅者
```

规则：

- **父持有子，子不反向引用父**；业务关联用 ID（`venue_id`、`court_id`、`link_id`），不互相持有对象。
- **用户意图与客观数据分离**：`offset_days`、`AutoConfig` 属于 Config；`Venue` / `Court` 只描述场地与预约规则。营业时间来自服务端查询（`BookingRules.from_query`），查询前用默认网格 08:00–23:00，绝不用用户配置推断。
- **任务配置与运行态分离**：任务启动即冻结成快照（`AutoPlan`、`ActionTask` 的操作参数）。运行中的任务不持有 Venue/Court 对象，也不读取热重载后的配置。
- **订单与任务独立**：订单由订单列表刷新或下单成功响应产生，不反向引用任务；任务结果保存在任务自身，注销后进入 `Scheduler.history`。
- **单一事实来源**：派生信息（目标日期、展示名称、可约时段）一律计算得到，不另存副本。

## 4. 数据结构

| 类型 | 字段要点 |
|---|---|
| `ReservationTarget` | `venue_id`、`court_id`、`start`、`end`；`selected` 表示是否已选目标场地。查询与下单接口都要求 gymId 与 groundId |
| `Config` | `user`、`offset_days{venue}`、`auto{venue: AutoConfig}`；`primary` 为默认场馆 |
| `AutoConfig` | `target: ReservationTarget`、`trigger_at`（`HH:MM:SS[.fff]`）、`daily_restart` |
| `Venue` | `category`、`id`、`name`、`icon`、`courts{no: Court}`、`rules: BookingRules \| None`；`supports_leak` 仅 `badminton` 为真 |
| `Court` | `id`、`no`（字符串）、`name`（配置时确定，如 `练习场A场`）、`availability{date: CourtAvailability}` |
| `BookingRules` | `block`（默认 30 分钟）、`max_minutes`（默认 120）、`grid`、`closed`；`from_query` 从服务端 `getOrderTimeConfigList` 解析，`open_minutes()` 派生运营时段 |
| `AutoState` / `LeakState` | 每场馆的自动预约阶段与检漏进度；`VenueState` 是二者之和，由 `Runtime.state(venue)` 持有 |
| `LeakRound` | 检漏整轮查询进度：`date`（当前查询日期）、`total`（本次查询场地总数，来自实际配置）、`done`（已返回）、`ok`、`failed`；查询中数量 = `total - done`。由 WatchTask 写入 `LeakState.round` 并交给 `scan_courts()` 直接累加，只有这一份进度 |
| `Order` | 有效订单：`id`、`target`、`date`、`venue_name`、`court_name`；手动刷新时整表来自服务端，下单成功后由响应中的订单对象直接登记 |
| `OrderAttempt` | 一次下单的独立快照：`scope`（manual/auto/leak）、`venue`、`target`、`date`、`court_no/name`、`phase`（preparing/sending/result）、`sent_at`、`returned_at`、`link_id`、`result` |
| `Operation` | `execute`、`last_called_at`；`__call__(due_at, *args, **kwargs)` 返回实际结果或 `SKIPPED`；开始执行即记录时间戳 |
| `Task` | `id`、`name`、`ops`、`priority`（实时优先级）、`completed`、`stop_requested`、`result`、`error`、`reason`（success / failed / skipped / stopped / missed）、`update_priority()`、`stop()`、`run()`、`_run()`、`finish(result, error, reason=...)`、`wait()`、`describe()` |

## 5. 通信接口

### 5.1 主服务 HTTP / SSE（`app.py`）

| 方法 | 路径 | 请求体 / 返回 |
|---|---|---|
| GET | `/api/health` | 固定应用标识 `badminton-server` 与运行状态 `ok` |
| GET | `/api/state` | `engine.snapshot()`：`config`（含 `ready` / `syncing`）、`jobs`、`courts`、`logs`、`leak_found`、`orders`、`order`、`device`、`system` |
| GET | `/api/stream` | SSE：`snapshot`、`device.updated`、`jobs`、`log`、`config.updated`、`refresh.result/reset/done`、`order.state/result`、`orders.updated`、`leak.found`；20s 无事件发 `: ping` |
| PATCH | `/api/config` | `venue`、`offset_days`、`token`、`slot_start`、`slot_end`、`save_order_at`、`court_no`、`daily_restart` |
| PUT | `/api/jobs/{name}` | `name ∈ {auto, refresh, leak, vid}`，`venue`、`running`、可选 `date`；旧任务仍在安全退出时 `auto` / `leak` 返回「正在停止，请稍候」而不是启动成功 |
| POST | `/api/reserve` | `venue`、`court_no`、`start`、`end`、可选 `date` |
| GET | `/api/orders` | 注册 `ActionTask(ops.refresh_orders)` 并返回其结果（订单列表） |
| DELETE | `/api/orders/{order_id}` | 注册 `ActionTask(ops.cancel_order, order_id)` 并返回其结果 |
| POST | `/api/reserve` | 校验后注册 `ActionTask(ops.reserve, target)`，受理即返回 |
| POST | `/api/token/fetch` | 注册 `ActionTask(ops.refresh_token)`，返回其获取结果；被全局去重时返回「操作已跳过」。首次取得完整凭证时由凭证上报自动触发一次配置同步 |
| POST | `/api/config/sync` | 用当前完整凭证重新查询场馆与场地、生成 `config.toml`；返回 `{ok, msg}` |
| GET | `/api/device` | 与 `/api/state.device` 相同的采集端状态 |
| WS | `/api/device/ws` | 采集端连接（服务端最多接受一个，第二个以 4409 关闭；网络访问由 Tailscale 控制） |

`venue` 由请求体显式给出，服务端不保存"当前选中场馆"。`snapshot().jobs` 包含按场馆的任务状态、VID 池状态与 `scheduler`；状态变化时以 1s 粒度发布 `jobs` 事件，不逐 tick 推送（等待期间有其他事件时结束时补发一次），任务注册、执行权切换与注销另外立即发布。`scheduler` 由 `Scheduler.snapshot()` 生成；前端只用 `tasks` 与 `holder`（任务队列），`history` 保留在接口中供诊断：

| 字段 | 含义 |
|---|---|
| `tasks[]` | 全部当前注册任务，按 `priority` 降序、相同优先级按注册顺序（稳定排序）：`id`、`name`、`priority`（调度器实际用于排序的实时值）、`state` |
| `state` | `executing`（正在执行）、`ready`（已到期，优先级大于 0，按顺序排队）、`waiting`（尚未到期，优先级 0）、`stopping`（已提交停止请求，本次执行结束后注销；优先于其他状态显示） |
| `holder` | 当前持有执行权的任务 `id` 与 `name`，空闲时为 `null` |
| `history` | 全部已注销任务的结束记录：`{任务 ID: {result, error, reason}}`，保留最近 50 条；`reason` 由任务自己给出（`success` / `failed` / `skipped` / `stopped` / `missed`），`result` 为 Operation 的实际返回值，被时间戳去重（`skipped`）时为 `null` |

注册、开始执行与注销都会立即发布一次 `jobs` 事件（`Scheduler.on_change` → `Engine.publish_jobs`），短任务因此在面板上仍然可见；1s 粒度的状态发布仍然保留。`state` 完全由任务自身字段与 `current` 派生，不另存副本。`priority` 在注册时计算一次，`Scheduler.snapshot()` 生成快照前再刷新除 `current` 之外的全部任务，因此有任务在执行时其余任务（新注册的一次性操作、进入临界阶段的自动任务）的优先级仍然实时。

任务 ID：`auto:<venue>`、`watch:<venue>`、`refresh:<venue>:<date>:<序号>`、`reserve:<venue>:<court>:<date>:<start>-<end>`、`orders:<序号>`、`cancel:<序号>`、`token:<序号>`、`vid:start:<序号>`、`vid:stop:<序号>`。`refresh:*`、`reserve:*` 的固定前缀用于判断场馆的运行状态与重复提交。

### 5.2 主服务 ↔ 采集端（`packages/protocol`）

| 消息 | 方向 | payload |
|---|---|---|
| `hello` | 两端 → 对方 | `protocol`（版本 2；不一致时拒绝握手） |
| `credential_report` | 采集端 → 主服务 | 当前完整凭证：`token`、`issued_at`、`user`（`id` / `customer_id` / `name` / `tel`，均为字符串）；独立的凭证上报事件，不与刷新请求绑定 |
| `refresh_request` | 主服务 → 采集端 | 只有 `id`：请求执行一次窗口刷新 |
| `refresh_result` | 采集端 → 主服务 | `id`、`ok`（是否成功发出刷新快捷键）、`reason`、`elapsed_ms` |

`Envelope.to_dict()` / `from_dict()` 是消息序列化边界。**刷新事务完全属于主服务**：`refresh_request` 时记下当时的 token（`token_before`），采集端只回答窗口操作是否完成，是否拿到新 Token 由之后的 `credential_report` 判断；两条消息可以按任意顺序到达。窗口刷新成功但 Token 未更新时继续等待，直到收到新 token 或 Server 超时；窗口刷新失败立即结束。同一时刻只有一个在途刷新，并发调用共享同一结果，等待上限为调用预算 + 窗口预算（7s）+ 消息往返余量（5s）。

`CollectorLink` 由连接和在途请求派生 `offline`、`online`、`refreshing`，并保存最近一次刷新结果。HTTP 快照、`device.updated` 和 SSE 首帧使用同一状态；浏览器在 SSE 重新同步之前不允许发起自动获取。页面请求与内部任务走同一条获取入口：已有获取在途时共享同一结果，不会各自发起新的窗口刷新。

### 5.3 采集端内部

采集端运行态只有一份（`Collector`）：`credential` 是唯一完整凭证，`connection` 是唯一 Server 连接，`ready` 表示该连接已完成握手，`send_lock` 保证发送与连接初始化同步的顺序；凭证与连接状态只在 asyncio 主事件循环中修改。

- **凭证更新**：采集只提供两种更新——完整 `Credential`（初始化）与 `TokenUpdate`（新 token + 签发时间）。`Collector.accept()` 是唯一入口：已有凭证时忽略再次初始化，新 token 相同时不改动；`credential` 为空即表示尚未初始化。是否接受初始化由采集端决定，mitm 插件不保存该状态。
- **初始化与刷新两条路径**：`mitm_addon` 在 mitmdump 子进程里运行，目标域名与界面标题来自 `protocol.ReservationSite`。`getUserIdByCode` 响应只投递新 Token；其余响应按初始化处理——用户资料取自 `getUserInfoByUserid` 成功响应，归属由该次请求的 `token` 决定，响应回显的 token 必须与请求一致，资料齐全才投递完整凭证。
- **投递**：插件的投递体 `POST` 到 `http://127.0.0.1:8765/credential`。接收端只绑定 127.0.0.1，只接受 `/credential` 路径；`Capture` 校验并转换为 `Credential` 或 `TokenUpdate`，经 `asyncio.run_coroutine_threadsafe` 交给事件循环，等待 `accept()` 完成后才回 HTTP。发送方与接收方共用 `INBOX_TIMEOUT`（7s）：请求在时限内没有 2xx 应答即按投递失败处理。接收端关闭在线程中执行，不阻塞事件循环。`Capture` 不保存凭证、不判断初始化状态、不管理刷新任务。mitmdump 的标准输出与日志都经管道转发，只保留 `[TOKEN]` 状态、监听状态、告警与错误；`[TOKEN]` 日志只含事件类型、成功状态与错误原因，不含 Token 与用户资料。
- **上报**：`accept()` 在持有 `send_lock` 时直接上报；连接断开或上报失败时关闭该连接，保留已更新的本地凭证，主服务重连后先同步当前完整凭证。
- **刷新**：`refresh_request` 到达后只做一次窗口操作（`window.refresh()`，内部线程串行、预算 7s），然后回答 `refresh_result`；等待窗口期间不影响凭证上报。

主服务只把完整凭证保存在内存中。首次取得凭证且尚无完整业务配置时，`Engine` 在单个异步任务里调用 `setup.sync_config()` 查询场馆与场地并生成 `config.toml`，随后热重载并发布 `config.updated`；这两类查询使用 `Operations.authenticated_request`，与业务请求共用同一套鉴权恢复，不再有第二套 Token 失效处理。同一账号的 Token 刷新只更新内存凭证。账号在运行期间固定：同步时发现凭证账号与现有配置账号不一致，直接拒绝并提示重新初始化后重启服务，不做热切换。配置同步只允许一个在途任务（`request_sync()` 共享同一个 `asyncio.Task`），自动初始化、凭证上报与手动同步都调用它。

### 5.4 主服务 → 预约网站（`utils/http.py`）

- `BASE_URL = https://reservation.sustech.edu.cn`；查询 `getOrderTimeConfigList`，下单 `saveOrder`，订单 `getOrderPageListByParam` / `getOrderDetailByParam` / `operatOrder`（统一由 `order_request_once()` 发送），验证码 `captcha/generate/d` + `captcha/check/d`，自动配置 `getAppGymPageByCustomerId`（场馆）与 `getAppGroundPageByGymId`（场地），两者共用 14 次 / 8.7 秒的 GET 限流。
- 每个业务接口只有一个单次发送函数：`get_order_once()`（场地查询）、`save_order_once()`（下单）、`order_request_once()`（订单接口）、`list_gyms_once()` / `list_grounds_once()`（场馆与场地分页）。它们只发送请求、解析业务响应，返回 `{ok, auth_fail, error}`（下单另带 `sent` / `http_status` / 时间信息），不判断是否恢复凭证、也不重试。
- **成功后冷却**：`save_order_once()` 自己保证成功预约后 `_SAVE_ORDER_MIN_INTERVAL`（5s）内不再发送新的 `saveOrder`，间隔不足就等待剩余时间。手动、自动、检漏与两种重发走同一条路径，没有自动模式的特殊分支。业务任务由 Scheduler 串行执行，单飞请求不会与其他下单重叠，因此冷却不需要锁，只用模块级 `_save_success_at`（单调时钟）记录上次成功时刻；它与 `Operation.last_called_at`（业务操作执行时间）职责不同。
- **`sent` 语义**：`saveOrder` 真正发出即 `sent=True`，包括网络异常、超时与鉴权失败；没有发出请求时返回 `sent=False`（未取得 Token 或账号不一致），此时没有任何请求离开本机。
- `is_auth_fail(payload, status)` 是**唯一的鉴权失败判断**：HTTP 401/403（`AUTH_STATUS`）、业务响应中的鉴权错误（`msg` 含「鉴权失败」、token 失效/无效/过期，`code` 为 401/403），或已由该函数标记过 `auth_fail` 的返回结构。所有发送函数都用它标记结果，不再有 `AuthRejected` 之类的第二种判断。
- 明确的 HTTP 401/403 表示请求未被受理：`save_order_once()` 标记 `auth_fail`，非 JSON 响应也不会漏掉鉴权恢复。`is_transient(reply)` 是**唯一的可重发失败判断**：已发出请求且 HTTP 状态码为 5xx，或没有 HTTP 响应（超时、连接中断）。重发由调用方（`Operations._save_order`）执行，单次发送函数自己不重试。

### 5.5 统一 Token 获取与鉴权恢复（`Operations`）

```python
# 唯一的实际 Token 获取；Operation 是 last_called_at 的唯一写入者
self._token_operation = Operation(self._fetch_new_token)
self._token_fetch = None

async def refresh_token(self, due_at):
    if time.time() < due_at:                        return SKIPPED
    if self._token_fetch and not self._token_fetch.done():
        return await asyncio.shield(self._token_fetch)      # 并发调用共享
    self._token_fetch = asyncio.create_task(self._token_operation(due_at))
    return await asyncio.shield(self._token_fetch)

async def recover_token(self, failed_token):
    if runtime.token and runtime.token != failed_token:      # 已有新 Token：直接复用
        return {"ok": True}
    outcome = await self.refresh_token(time.time())
    if outcome is SKIPPED:                      return {"ok": False, ...}
    if runtime.token and runtime.token != failed_token:      return {"ok": True}
    return {"ok": False, ...}

async def authenticated_request(self, send, *, account):
    result = None
    for _ in range(2):
        if not runtime.token:
            await refresh_token(time.time())             # 并发失败共享同一次获取
        token = runtime.token                            # 本次实际发送的 Token 快照
        if not token:                          return result or auth_error("未取得 Token")
        if account != 当前凭证账号:               return result or auth_error("账号不一致，请重启服务")
        reply = await send(token)
        if reply.get("sent") is False:         return result or reply
        result = reply
        if not is_auth_fail(result):                     break
        recovered = await recover_token(token)           # 恢复失败时的那个 Token
        if not recovered["ok"]:                          break
    return result
```

- **单一入口**：场地查询 `_query_court`、订单列表 / 详情 / 取消 `_order_api`、预约 `_save_order`、配置同步中的场馆与场地列表（`setup.collect_venues` 使用 Engine 传入的同一个入口）全部经 `authenticated_request`。业务函数只发送请求并解析业务响应，不自行判断鉴权失败或调用 Token 恢复。
- **单次业务请求层级**：恢复与重发只发生在一次请求内部，不重新执行整个 Operation。
- **Token 快照**：每次发送都用局部变量保存实际使用的 Token，鉴权失败时恢复的是这个 Token；绝不用响应到达时的 `runtime.token` 判断哪个 Token 失效。等待响应期间其他请求已换成新 Token 时，`recover_token` 发现后直接复用。
- **鉴权层不处理任务生命周期**：请求入口不感知任务是否停止、是否被抢占；任务应当继续还是结束由 Task 自己决定。
- **`sent`**：只有下单的 `save_order_once()` 维护该字段并统一标记 `sent=True`（含网络异常与鉴权失败）；查询类结果不带 `sent`，也不会被误标为未发送。
- **写请求**：`saveOrder` 的每次发送（包括鉴权重发与可重发失败的重发）都在 `save_order_once()` 内遵守同一个成功后 5 秒冷却，所有模式没有例外。发送前不做停止检查：已经开始的下单自然完成。
- **取消订单**：订单详情与取消走同一条路径，失败时提示刷新订单。
- **统一 Token 获取**：主动刷新（页面「自动获取 Token」的 ActionTask）、AutoTask 的提前获取、鉴权恢复与首次初始化都调用 `refresh_token(due_at)`，实际获取只有 `_token_operation`。同时发生的鉴权失败等待同一个 `_token_fetch`。
- **不递归**：采集端凭证捕获 `CollectorLink.request_refresh()` 是原始请求，不经过 `authenticated_request`。
- **账号固定**：`Operations.bind(account=...)` 注入当前凭证账号；账号不一致时直接返回错误，不会用新账号凭证重发。
- **关闭**：`Operations.shutdown()` 取消并回收共享的 Token 获取任务。
- 日志统一为 `[鉴权] Token 获取成功/失败：<原因>`、`[鉴权] Token 恢复成功/失败：<原因>`、`[鉴权] Token 已由其他请求恢复，直接复用`。

## 6. Operation、Task 与 Scheduler

只有三层：`Task` 组织 Operation 并维护生命周期，`Operation` 负责时间判断与业务执行，`Scheduler` 按优先级让唯一一个 Task 持有执行权。

### 6.1 Operation

```python
class Operation:
    def __init__(self, execute):
        self.execute = execute
        self.last_called_at = float("-inf")

    async def __call__(self, due_at, *args, **kwargs):
        now = time.time()
        if now < due_at or self.last_called_at >= due_at:
            return SKIPPED
        self.last_called_at = now
        return await self.execute(*args, **kwargs)
```

- **全局去重**：每个 Operation 只有一个 `last_called_at`，不区分场馆、场地、任务与预约目标。同一 `due_at` 之后的调用一律返回 `SKIPPED`；并发查询必须使用不同的 `due_at`（检漏整轮就是如此）。
- **时间戳**：统一使用 Unix 时间戳（`time.time()`）；`due_at` 是计划执行的绝对时刻。只要开始执行就保留本次时间戳，业务结果（成功、失败、异常）都不会回滚。
- **返回值**：`SKIPPED` 是一个独立对象，与实际执行的成功、失败结果（包括 `None`）区分；文案统一为「操作已跳过」。
- **业务重试在内部**：鉴权恢复后的重发与下单的可重发失败重试都在 Operation 内完成，两者彼此独立，各自最多一次。
- 全局清单：`_token_operation`（实际 Token 获取）、`start_vid_pool`、`stop_vid_pool`、`refresh_courts`、`scan_courts`、`reserve`、`refresh_orders`、`cancel_order`。Token 与单场地的 HTTP 查询分别是 `Operations.refresh_token()` / `_query_court()` 内部工具，不额外占用 `due_at`。
- **全部刷新**：`refresh_courts` 先探测首个场地，成功后并发刷新其余场地；探测最多 `PROBE_MAX_TRIES = 2` 次。
- **检漏扫描**：外部 `due_at` 只决定一轮是否执行；一个日期的全部场地并发查询，按完成顺序处理，首个可预约场地立即返回为答案，其余查询协程取消并回收。查询总量受 14 次 / 8.7 秒 GET 共享限流约束。
- **结果落地**：查询结果直接写入对应 `Court`（成功 `update`，失败 `clear`），同时更新场馆 `rules` 并发布 `refresh.result`；任务运行期间不修改场馆与场地结构，因此不做 ID 比对。

### 6.2 Task

```python
class Task(ABC):
    def __init__(self, task_id, name, ops): ...
        # priority=0, completed=False, stop_requested=False, result=None, reason=None

    @abstractmethod
    def update_priority(self): ...

    def stop(self):  self.stop_requested = True; self.priority = 0

    async def run(self):
        try:    await self._run()
        except Exception as exc:  log.exception(...); self.finish(error=str(exc), reason="failed")

    def finish(self, result=None, error=None, *, reason):
        self.result, self.error, self.reason = result, error, reason
        self.completed, self.priority = True, 0
        # 叫醒 wait() 的 HTTP 调用方（共享 Future，用 shield 等待）
```

- 基类统一异常处理、完成状态与结果 Future；`finish()` 叫醒所有 `wait()` 的 HTTP 调用方。
- **停止**：`stop()` 只做标记。未开始的任务下一轮调度直接注销；执行中的任务本次执行自然结束后注销，不会中途打断。
- **结束原因**：`reason` 取 `success` / `failed` / `skipped` / `stopped` / `missed`，由任务在结束处显式给出，前端直接展示。
- 任务之间不互相判断运行状态，也不调用 Scheduler 的方法；互斥只存在于订单层（`Operations.current_order`）。

| 任务 | 任务 ID | 优先级 | 行为 |
|---|---|---:|---|
| `AutoTask` | `auto:<venue>` | 0 / 50 | 触发时刻前 `CRITICAL_LEAD`（900s）起为 50；其余时间为 0 |
| `ActionTask` | `reserve:*`、`refresh:*`、`orders:*`、`cancel:*`、`token:*`、`vid:*` | 100 | 所有一次性用户操作固定 100；完成后注销 |
| `WatchTask` | `watch:<venue>` | 0 / 10 | 到达下一轮查询时刻为 10，等待下一轮期间为 0；仅羽毛球 |

优先级由 Task 自己计算，Scheduler 只比较数值；优先级 0 的任务不参与执行权竞争，相同优先级按注册顺序。

### 6.3 Scheduler

```python
async def schedule(self):
    while True:
        self._remove_finished_tasks()
        for task in self.tasks.values():
            task.update_priority()
        self.current = max((task for task in self.tasks.values()
                            if task.priority > 0 and not task.stop_requested
                            and not task.completed),
                           key=lambda task: task.priority, default=None)
        if self.current is not None:
            self._changed()
            await self.current.run()          # 非抢占：一次执行自然结束
            self.current = None
            self._remove_finished_tasks()
            self._changed()
        await asyncio.sleep(0.05)
```

- **非抢占式**：Scheduler 只负责选择下一个任务。已经开始执行的 `run()` 不因其他任务注册、优先级变化或停止请求而中断；期间到达的高优先级任务在下一次选择时执行。
- **唯一执行**：`run()` 直接在调度协程里 `await`，不创建独立 worker，也没有执行权交接。业务 Operation 因此始终串行执行。
- **注册顺序**：`tasks` 是普通 dict，插入顺序即注册顺序；`max()` 取第一个最大值，因此同优先级先注册先执行。
- **注销**：已完成或已停止的任务在选择前注销；正在执行的那个任务只在本次 `run()` 返回后注销。结束记录（`result` / `error` / `reason`）进入 `history`。
- **快照发布**：`register()`、`stop()`、开始执行与注销通过 `on_change` 通知 Engine 立即发布一次 `jobs` 事件；`snapshot()` 在生成前刷新除 `current` 外全部任务的优先级，执行期间前端也能看到最新优先级。
- **不包含任务分支**：Scheduler 只比较数值，不判断 AutoTask / WatchTask / ActionTask。

### 6.4 AutoTask（精确预约）

```python
def update_priority(self):
    if self.completed or self.stop_requested:  self.priority = 0
    elif now() >= critical_start:              self.priority = 50    # trigger - 900s
    else:                                      self.priority = 0

async def _run(self):
    if stop_requested:                         结束：已停止（reason=stopped）
    if now() >= trigger:                       结束：错过触发时刻（reason=missed）
    await ops.refresh_courts(trigger - TOKEN_LEAD, venue, date)  # 提前量 45s；失败只记录警告
    await ops.start_vid_pool(trigger - VID_LEAD)           # 提前量 30s
    if now() < trigger - ORDER_LEAD:           返回调度器，等待下一次调度
    result = await ops.reserve(trigger - ORDER_LEAD, target, trigger_at=trigger, scope="auto")
    记录结果并结束本次自动预约
```

- 计划快照（`AutoPlan`：目标场地、日期、触发时刻）在任务创建时冻结。
- `due_at` 由 `trigger_at` 换算：只读探测为触发前 45s，VID 池为触发前 30s，下单为触发前 0.2s。
- **生命周期**：只读探测用一次目标日期的场地刷新验证 Token，鉴权失效在这里由统一入口恢复；探测失败只记录警告并继续计划。停止、错过触发时刻与正常完成分别使用 `stopped`、`missed`、`success` / `failed`。
- **一次执行一个阶段**：每次 `_run()` 推进已经到期的阶段后返回 Scheduler。临界阶段内没有到期 Operation 时 `_run()` 立即返回，但优先级保持 50，因此检漏查询（10）在这一窗口内自然排在它之后。
- **临界窗口 900s**：提前 15 分钟取得优先级 50，使检漏任务充分让渡；到 45s 探测时旧 Token 通常已过期，由探测触发现有鉴权恢复。
- **不补单**：到了触发时刻才获得执行机会时本次取消；已经开始的下单即使遇到冷却等待也发送完成。

### 6.5 WatchTask（检漏模式）

```python
def update_priority(self):
    if self.completed or self.stop_requested:  self.priority = 0
    elif time.time() >= self.next_scan_at:     self.priority = 10
    else:                                      self.priority = 0

async def _run(self):
    try:
        if ops.orders_error:                    # 订单列表未知：先查一次
            await ops.refresh_orders(now(), quiet=True)
        for date in self.target_dates():
            result = await ops.scan_courts(now(), venue, date)
            if result["found"]:
                await self._reserve(result["target"], result["found"])
                return
    except Exception:                          # 单轮异常只结束本轮
        记录本轮失败
    finally:
        self.plan_next_scan()
```

- 目标日期：最近三天内（20 点后多看一天）的周二与周四，已有有效预约的日期跳过；每块场地取 18:00–20:00 起算、尚未开始的第一个两小时时段。
- **当天是否已预约**：由本地订单列表（`booked_dates_in`）判断，手动刷新或本次下单成功登记后即为已知。列表未知（首次启动或上次刷新失败）时，本轮先查一次订单；仍然失败则跳过本轮，不猜。
- 一轮 = 逐目标日期并发查询；`LeakRound` 记录当前日期、场地总数、已完成、成功与失败，任务与 `scan_courts()` 共享同一个对象，进度随 `jobs` 快照发布。
- **状态语义**：`running` 为任务是否已注册；`scanning` 为本轮查询是否进行中；`round` 为当前日期的实际查询进度。
- **单轮异常不退出**：一轮中的任何异常只记录本轮失败并安排下一轮，任务继续检漏。
- **查询被去重或失败**：本轮没有可用结果，直接等待下一轮（`SKIPPED` 不派生额外状态）。
- **发现即预约**：找到目标后立即下单；预约成功即结束任务（`success`），失败则记录结果并等待下一轮。剩余查询协程在该轮结束时取消并回收。
- **非抢占**：一轮执行结束才返回调度器；自动任务进入临界阶段（优先级 50）时，检漏的下一轮自然排在它之后。

### 6.6 ActionTask（一次性用户操作）

```python
class ActionTask(Task):
    def __init__(self, task_id, name, ops, operation, *args, **kwargs): ...
        self.due_at = time.time()        # 参数在任务创建时确定

    def update_priority(self):
        self.priority = 0 if self.completed or self.stop_requested else 100

    async def _run(self):
        result = await self.operation(self.due_at, *self.args, **self.kwargs)
        if result is SKIPPED:  self.finish(reason="skipped"); return
        self.finish(result, reason="success" if result.get("ok") else "failed")
```

| 操作 | 任务 |
|---|---|
| 点击空闲场地下单 | `ActionTask(ops.reserve, target, venue=..., date=..., scope="manual")` |
| 刷新场地 | `ActionTask(ops.refresh_courts, venue, date)` |
| 刷新订单 / 取消订单 | `ActionTask(ops.refresh_orders)` / `ActionTask(ops.cancel_order, order_id)` |
| 自动获取 Token | `ActionTask(ops.refresh_token)` |
| 启动 / 停止 VID 池 | `ActionTask(ops.start_vid_pool)` / `ActionTask(ops.stop_vid_pool)` |

需要等待结果的 HTTP 调用方（订单刷新、取消、Token、VID 启停）通过 `task.wait()` 等待 `finish()`。

## 7. 订单协调

- 全局唯一 `Operations.current_order`：同一时刻最多一笔订单处于"准备中/发送中"。
- 下单只有一次业务调用：所有模式都走 `_reserve → _save_order`，没有模式分支。
- 明确被拒绝的鉴权失败（HTTP 401/403）由统一鉴权入口恢复凭证并重发一次；重发仍被拒绝时本次下单失败。
- 可重发的失败（HTTP 5xx、超时、连接中断）等待 1s 后重发一次，复用同一个 `vid`；平台按该 id 去重，重发不会产生两笔订单。
- 下单成功后直接登记本地订单：取 `saveOrder` 响应中的订单对象加入订单列表并发布 `orders.updated`，不等订单列表刷新；手动刷新会用服务端列表整表替换。
- 取消订单先刷新、再校验状态、再提交，失败时提示刷新订单。

## 8. 配置

- 主服务的 Linux 和 Windows 启动脚本从仓库根目录运行 `uv run --package badminton-server`，只同步主服务及其依赖；Windows 的 `start.cmd` → `start-server.ps1` 与采集端共用 `%USERPROFILE%\.local\bin` 下的 uv 和仓库根目录的 `.venv`（`uv sync` 同步整个 workspace，先后启动两个程序不会移除对方依赖），直接使用已提交的 `web_dist`，不启动采集端。默认数据目录是脚本目录，监听回环地址；不覆盖现有配置。主服务写 `logs/debug.log`。若 `tailscale ip -4` 返回有效的 Tailnet IPv4，同时绑定该地址（不绑定 LAN 或通配地址）。Tailnet 只开放页面、静态资源、健康检查和只读状态；完整接口仅限回环。Tailnet 的访问策略由 Tailscale ACL 管理。
- 首次启动的 Collector 发现（`server.app.configure_collector`，在 `config.toml` 骨架初始化之后、`listeners.run()` 之前）：先用 `parse_device` 读取 `[device]`，`host` 已有值时直接沿用；否则在 Windows 上先以同机 `127.0.0.1`（`Local Collector (this machine)`）为候选，再追加 `tailscale status --json` 中 `Peer` 为 `OS == windows`、`Online` 为 true 且带 Tailscale IPv4 的设备（按名称排序）——同机部署因此不经过 Tailscale；候选用 `print` / `input` 展示清单，单设备请求 `[Y/n]` 确认、多设备按编号选择（0 跳过），确认后复用 `write_config` 只写 `[device] host` 与 `port`（8766），保留其它字段。Tailscale 未安装、未登录或无在线 Windows 设备时打印原因，主服务以采集端离线状态照常启动；非交互式启动不调用 `input`，直接带着已保存地址启动。设备在线只代表候选，实际连接以 `CollectorLink` 的 WebSocket 协议握手成功为准；后续启动沿用已保存地址与现有断线重连。不提供端口扫描、后台发现或自动切换。
- 采集端是 Windows 专用程序，数据目录由 `--data-dir` 指定（默认当前工作目录），写 `collector.log`。不需要配置文件，也不读取任何端口配置：mitm 127.0.0.1:8080、凭证接收 127.0.0.1:8765、设备通道 0.0.0.0:8766，与启动脚本 `start-collector.ps1` 的端口一致。设备通道由主服务经 Tailscale 主动拨号，采集端不获取自身地址、不做来源判断；8766 携带凭证与控制能力，必须由 Windows 防火墙与 Tailscale ACL 限制为可信设备访问。
- 主服务配置结构：`[user]`、`[order].token`、`[venues.<key>]`（`id`、`name`、`icon`、`offset_days`）、`[venues.<key>.auto]`（`slot_start`、`slot_end`、`save_order_at`、`court_no`、`daily_restart`）、`[venues.<key>.courts]`。
- `key` 只能是 `badminton` 或 `tennis`；场地编号与 ID 一律为字符串。
- 写入是"读 → 改 → 解析校验 → 原子替换"，并保留 mtime 以免触发二次热重载；写入失败不会留下半截文件。
- 只接受多场馆结构，旧版单场馆配置不迁移、不猜测。
- 热重载每 1s 检查 mtime，整棵 `Config` / `Venues` 一次替换；同一场馆 ID + 场地 ID 的查询结果与预约规则会被继承。
- 跨天时按场馆 `daily_restart` 决定是否启动全自动；网球默认关闭，未选目标场地时不启动。
- 下单前只读探测的提前量（45s）与 VID 池提前量（30s）是自动预约的固定业务参数，不通过配置文件调整；全部刷新的探测次数固定为 2。

## 9. 前端（`web/src`）

- `@heroui/react` v3 + Tailwind；`store.ts` 维护单一状态树，`/api/stream` 是唯一实时源，断线自动重连；页面首次加载拉取 `/api/state`。
- 顶部场馆选择器只切换页面显示的场馆，选择存在于该浏览器会话中，服务端不保存。
- 导航为「场馆预约 / 订单管理 / 系统设置」三页；全局右侧 `TaskQueue.tsx` 以 240px 窄栏展示 `jobs.scheduler.tasks`（名称与实时优先级），`holder` 对应的任务高亮，无任务时显示「暂无任务」；该栏 `xl` 以下隐藏。
- 每个组件的请求都显式携带 `venue`；另一个场馆的 SSE 事件只更新后台数据。
- 场馆预约页（`Reservation.tsx`）的手动预约只有一条交互流程：刷新场地 → 可抢场地（`Availability`）→ 点击具体场地与时段 → `POST /api/reserve` → 注册 `ActionTask(ops.reserve)`。不提供场地/时段手工表单，也没有独立的手动模式面板。
- 场馆预约页从上到下为：自动预约（`AutoPanel.tsx`）、检漏模式（`WatchPanel.tsx`，仅 `supports_leak` 场馆）、日期与场地刷新、可抢场地与占用情况。检漏状态由 `running` / `scanning` / `round` 派生：未启动、等待下一轮、正在查询 `done/total`、正在预约、预约成功。
- VID 池状态与启停位于系统设置的「采集端连接」面板，启动/停止作为一次性操作参与调度。
- 全自动与检漏按钮按调度快照中的 `state === 'stopping'` 显示「停止中」并禁止重复启动；服务端在旧任务安全注销前返回「正在停止，请稍候」，不会回报启动成功。
- Vite 将页面构建到 `apps/server/src/server/web_dist`，静态资源随 Server wheel 分发，由 FastAPI 提供。

## 10. 已知边界

- 只服务单用户、单账号、单采集端；不做多用户、多机、队列、数据库或微服务。
- **非抢占式优先级调度**：任务按优先级依次执行，一次执行开始后自然完成；用户主动避免在自动预约临界阶段进行其他操作。低概率的操作冲突允许失败，出现实际问题后再针对优化。
- 普通故障用重启解决，不追求企业级高可用。
- 检漏的两轮间隔（10s）与下单前取 VID 的行为是固定业务参数，不读取配置文件。
- 采集端与窗口操作只能在 Windows 实机验证。
