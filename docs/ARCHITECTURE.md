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
├── booking.py             Booking：查询/刷新场地、全部下单入口 reserve_target、
│                          当前订单协调、订单列表刷新/取消/核对（鉴权失败统一交给 Engine）
├── device.py              CredentialStore（唯一凭证写入点）与 CollectorLink（唯一采集端连接）
├── diagnostics/snapshot.py 命令行诊断快照（运行态 + 采集端 + 可疑日志），不上传
├── structures/
│   ├── common.py          ReservationTarget
│   ├── config.py          User / AutoConfig / Config（用户意图）
│   ├── venue.py           Venue / Court / CourtAvailability / BookingRules（客观场地与预约规则）
│   ├── job.py             AutoPlan / ManualPlan / RefreshPlan、AutoState / RefreshState /
│   │                      LeakState + LeakRound、VenueState、EventBus、Task 基类、Operation
│   ├── order.py           Order（服务端订单）与 OrderAttempt（一次下单的独立快照）
│   ├── settings.py        config.toml 解析（parse_config）、原子写入、整树替换、授权采集端
│   └── state.py           Runtime：Config / Venues / Jobs / Orders / token / EventBus 的根
├── tasks/
│   ├── scheduler.py       Jobs：50ms 周期调度、任务注册、优先级选择、Operation 唯一回收
│   ├── auto.py            AutoTask 与 start_auto / stop_auto / auto_state
│   ├── manual.py          ManualTask（共用 Booking.reserve_target）
│   ├── leak.py            LeakTask 与 start_leak / stop_leak / leak_state
│   ├── refresh.py         RefreshTask + RefreshTaskManager（探测后逐场地刷新）
│   └── orders.py          OrdersTask + OrdersTaskManager（订单刷新/取消，HTTP 调用方等待结果）
├── setup.py               由完整凭证查询场馆/场地并生成 config.toml（Engine 调用的普通业务模块）
├── utils/
│   ├── http.py            外部 HTTP 客户端、验证码、saveOrder 单次发送、订单接口、场馆/场地分页查询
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

依赖方向单向：`app.py → engine.py → booking.py / tasks/* / device.py / structures/* / utils/*`。`structures/job.py` 只被任务模块、`scheduler.py` 与 `engine.py`（调度快照）使用；`structures/state.py` 依赖 `tasks/scheduler.py`（`Jobs` 是运行态根的一支），其余结构模块不依赖任务模块。模块依赖无环。

## 3. 数据归属树

```
Runtime（state.py）
├── Config            用户意图：User、每个场馆的 offset_days 与 AutoConfig（目标场地、时段、触发时刻、跨天开关）
├── Venues            客观事实：每场馆的 Venue（id、名称、BookingRules）与 Courts（编号、服务端 ID、可用时段）
├── Jobs              任务运行态：registered、selected、results、operation、vid_running、每场馆 VenueState
├── Orders            Booking 持有：服务端订单列表与唯一的 current_order（在途 OrderAttempt）
├── token             会话凭证（内存）
└── EventBus          SSE 事件序号与订阅者
```

规则：

- **父持有子，子不反向引用父**；业务关联用 ID（`venue_id`、`court_id`、`link_id`），不互相持有对象。
- **用户意图与客观数据分离**：`offset_days`、`AutoConfig` 属于 Config；`Venue` / `Court` 只描述场地与预约规则。营业时间来自服务端查询（`BookingRules.from_query`），查询前用默认网格 08:00–23:00，绝不用用户配置推断。
- **任务配置与运行态分离**：任务启动即冻结成快照（`AutoPlan` / `ManualPlan` / `RefreshPlan` / `OrderAttempt`）。运行中的任务不持有 Venue/Court 对象，也不读取热重载后的配置。
- **订单与任务独立**：订单由订单列表刷新产生，不反向引用任务；任务历史结果保存在 `Jobs.results`，用 `link_id` 关联迟到的订单核对结果。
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
| `AutoState` / `RefreshState` / `LeakState` | 每场馆的任务阶段、消息与本次结果；`VenueState` 是三者之和，由 `Jobs.state(venue)` 持有 |
| `LeakRound` | 检漏整轮查询进度：`date`（当前查询日期）、`total`（本次查询场地总数，来自实际配置）、`done`（已返回）、`running`（在途与已完成合计）、`ok`、`failed`；查询中数量 = `running - done` |
| `Order` | 服务端订单：`id`、`target`、`date`、`venue_name`、`court_name`；`matches()` 按场馆 + 日期 + 时段匹配，双方都有 `court_id` 时严格比较 ID，否则回退名称 |
| `OrderAttempt` | 一次下单的独立快照：`scope`（manual/auto/leak）、`venue`、`target`、`date`、`court_no/name`、`phase`（preparing/sending/unconfirmed/result）、`sent_at`、`returned_at`、`link_id`、`result` |
| `Operation` | `owner`、`label`、`worker`；`occupied` 覆盖从启动到结果交接完成 |
| `Task` | `id`、`name`（调度面板显示名）、`priority`（实时优先级）、`normal_priority`（非临界阶段优先级）、`update_priority()`（只算优先级）、`run()`（同步且快速返回）、`on_result()`、`on_stop()`、`describe()`（调度面板描述）、`finish()` |

## 5. 通信接口

### 5.1 主服务 HTTP / SSE（`app.py`）

| 方法 | 路径 | 请求体 / 返回 |
|---|---|---|
| GET | `/api/health` | 固定应用标识 `badminton-server` 与运行状态 `ok` |
| GET | `/api/state` | `engine.snapshot()`：`config`（含 `ready` / `syncing`）、`jobs`、`courts`、`logs`、`leak_found`、`orders`、`order`、`device`、`system` |
| GET | `/api/stream` | SSE：`snapshot`、`device.updated`、`jobs`、`log`、`config.updated`、`refresh.reset/done`、`order.state/settled`、`orders.updated`、`leak.found`；20s 无事件发 `: ping` |
| PATCH | `/api/config` | `venue`、`offset_days`、`token`、`slot_start`、`slot_end`、`save_order_at`、`court_no`、`daily_restart` |
| PUT | `/api/jobs/{name}` | `name ∈ {auto, refresh, leak, vid}`，`venue`、`running`、可选 `date` |
| POST | `/api/reserve` | `venue`、`court_no`、`start`、`end`、可选 `date` |
| GET | `/api/orders` | 经 `OrdersTask` 刷新订单列表并返回 |
| DELETE | `/api/orders/{order_id}` | 经 `OrdersTask` 取消订单 |
| POST | `/api/token/fetch` | 经 `CollectorLink` 请求采集端刷新；首次取得完整凭证时自动触发一次配置同步 |
| POST | `/api/config/sync` | 用当前完整凭证重新查询场馆与场地、生成 `config.toml`；返回 `{ok, msg}` |
| GET | `/api/device` | 与 `/api/state.device` 相同的采集端状态 |
| WS | `/api/device/ws` | 采集端连接（服务端最多接受一个，第二个以 4409 关闭；网络访问由 Tailscale 控制） |

`venue` 由请求体显式给出，服务端不保存"当前选中场馆"。`snapshot().jobs` 包含按场馆的任务状态、VID 池状态与 `scheduler`；状态变化时以 1s 粒度发布 `jobs` 事件，不逐 tick 推送。`scheduler` 由 `Engine.scheduler_state()` 生成：

| 字段 | 含义 |
|---|---|
| `registered[]` | 全部当前注册任务，按 `priority` 降序：`id`、`name`、`priority`（调度器实际用于排序的实时值）、`normal_priority`、`state`、`selected`、`description` |
| `state` | `executing`（持有执行权的任务）、`stopping`（已提交停止请求）、`critical`（实时优先级高于常规优先级，处于临界阶段）、`ready`（优先级 > 0，等待调度）、`waiting`（优先级 0，等待触发） |
| `selected` | 调度器最近一次选择的任务 ID |
| `operation` | 当前 Operation 的 `owner` 与 `label` |
| `results` | 历史任务结果（按 `link_id` 或任务 ID 索引，保留最近 50 条） |

`description` 由各任务的 `Task.describe()` 给出：检漏为整轮进度，自动为计划与临界时刻，刷新的日期/场地数与探测次数，订单任务的动作对象。

### 5.2 主服务 ↔ 采集端（`packages/protocol`）

| 消息 | 方向 | payload |
|---|---|---|
| `hello` | 两端 → 对方 | `protocol`（版本 2；不一致时拒绝握手） |
| `credential_report` | 采集端 → 主服务 | 当前完整凭证：`token`、`issued_at`、`user`（`id` / `customer_id` / `name` / `tel`，均为字符串）；独立的凭证上报事件，不与刷新请求绑定 |
| `refresh_request` | 主服务 → 采集端 | 只有 `id`：请求执行一次窗口刷新 |
| `refresh_result` | 采集端 → 主服务 | `id`、`ok`（是否成功发出刷新快捷键）、`reason`、`elapsed_ms` |

`Envelope.to_dict()` / `from_dict()` 是消息序列化边界。**刷新事务完全属于主服务**：`refresh_request` 时记下当时的 token（`token_before`），采集端只回答窗口操作是否完成，是否拿到新 Token 由之后的 `credential_report` 判断；两条消息可以按任意顺序到达。窗口刷新成功但 Token 未更新时继续等待，直到收到新 token 或 Server 超时；窗口刷新失败立即结束。同一时刻只有一个在途刷新，并发调用共享同一结果，等待上限为调用预算 + 窗口预算（7s）+ 消息往返余量（5s）。

`CollectorLink` 由连接和在途请求派生 `offline`、`online`、`refreshing`，并保存最近一次刷新结果。HTTP 快照、`device.updated` 和 SSE 首帧使用同一状态；浏览器在 SSE 重新同步之前不允许发起自动获取。页面请求不会排队等待已有刷新，内部任务仍走同一刷新入口。

### 5.3 采集端内部

采集端运行态只有一份（`Collector`）：`credential` 是唯一完整凭证，`connection` 是唯一 Server 连接，`ready` 表示该连接已完成握手，`send_lock` 保证发送与连接初始化同步的顺序；凭证与连接状态只在 asyncio 主事件循环中修改。

- **凭证更新**：采集只提供两种更新——完整 `Credential`（初始化）与 `TokenUpdate`（新 token + 签发时间）。`Collector.accept()` 是唯一入口：已有凭证时忽略再次初始化，新 token 相同时不改动；`credential` 为空即表示尚未初始化。是否接受初始化由采集端决定，mitm 插件不保存该状态。
- **初始化与刷新两条路径**：`mitm_addon` 在 mitmdump 子进程里运行，目标域名与界面标题来自 `protocol.ReservationSite`。`getUserIdByCode` 响应只投递新 Token；其余响应按初始化处理——用户资料取自 `getUserInfoByUserid` 成功响应，归属由该次请求的 `token` 决定，响应回显的 token 必须与请求一致，资料齐全才投递完整凭证。
- **投递**：插件的投递体 `POST` 到 `http://127.0.0.1:8765/credential`。接收端只绑定 127.0.0.1，只接受 `/credential` 路径；`Capture` 校验并转换为 `Credential` 或 `TokenUpdate`，经 `asyncio.run_coroutine_threadsafe` 交给事件循环，等待 `accept()` 完成后才回 HTTP。发送方与接收方共用 `INBOX_TIMEOUT`（7s）：请求在时限内没有 2xx 应答即按投递失败处理。接收端关闭在线程中执行，不阻塞事件循环。`Capture` 不保存凭证、不判断初始化状态、不管理刷新任务。mitmdump 的标准输出与日志都经管道转发，只保留 `[TOKEN]` 状态、监听状态、告警与错误；`[TOKEN]` 日志只含事件类型、成功状态与错误原因，不含 Token 与用户资料。
- **上报**：`accept()` 在持有 `send_lock` 时直接上报；连接断开或上报失败时关闭该连接，保留已更新的本地凭证，主服务重连后先同步当前完整凭证。
- **刷新**：`refresh_request` 到达后只做一次窗口操作（`window.refresh()`，内部线程串行、预算 7s），然后回答 `refresh_result`；等待窗口期间不影响凭证上报。

主服务只把完整凭证保存在内存中。首次取得凭证且尚无完整业务配置时，`Engine` 在单个异步任务里调用 `setup.sync_config()` 查询场馆与场地并生成 `config.toml`，随后热重载并发布 `config.updated`。同一账号的 Token 刷新只更新内存凭证；账号变化时先等待旧账号任务安全结束，再同步新账号配置。凭证获取与配置同步是相互独立的结果。

### 5.4 主服务 → 预约网站（`utils/http.py`）

- `BASE_URL = https://reservation.sustech.edu.cn`；查询 `getOrderTimeConfigList`，下单 `saveOrder`，订单 `getOrderPageListByParam` / `getOrderDetailByParam` / `operatOrder`，验证码 `captcha/generate/d` + `captcha/check/d`，自动配置 `getAppGymPageByCustomerId`（场馆）与 `getAppGroundPageByGymId`（场地），两者共用 14 次 / 8.7 秒的 GET 限流。
- `is_auth_fail(payload, status)` 是**唯一的鉴权失败判断**：HTTP 401/403（`AUTH_STATUS`）或业务响应中的鉴权错误（`msg` 含「鉴权失败」、token 失效/无效/过期，`code` 为 401/403）。查询场地的 `get_order_once()` 与下单的 `save_order_once()` 都用它标记 `auth_fail`；`_get_data()`（场馆/场地下发）按同一判断抛 `AuthRejected`。`saveOrder` 超时或连接中断时结果是 `uncertain`，不会被当作鉴权失败。
- 所有业务请求入口遵循同一结构：`result = await request_once()`；`if result.auth_fail: await recover_auth(token_used)`；再按各自规则处理 `result`。

### 5.5 统一鉴权恢复（`Engine.recover_auth`）

```python
async def recover_auth(failed_token, action):
    async with token_fetch_lock:                       # 全进程唯一的 Token 锁
        if runtime.token != failed_token:
            return 已恢复                                  # 其他请求已经换过 Token
        result = await _refresh_token_once()            # 复用 CollectorLink.request_refresh
        if not result.ok or runtime.token == failed_token:
            reload_config(force=True)                   # 采集端随后补报的凭证
    # 锁外：完整配置时会请求一次同步，并发布 config.updated
    return 恢复成功 / 恢复失败(原因)
```

- **不重入锁**：`recover_auth` 内部只获取一次 `_token_fetch_lock`，刷新走 `_refresh_token_once()`；`fetch_token()` 同样在持锁时调用它。调用方一律在锁外调用 `recover_auth`，不会出现重复获取同一把锁的死锁。
- **合并并发恢复**：同一批请求因同一个旧 Token 失败时，第一个进入锁的请求执行刷新，其余请求在锁内看到 Token 已变化，直接复用结果；刷新失败时它们同样共享失败原因，不会各自反复请求采集端。
- **恢复成功后**：查询类接口重试一次（场地查询 `query_court(recover=True)`、订单列表与订单详情）；下单 `saveOrder` 保持单次发送，鉴权失败只恢复凭证、不重发，本次结果记为「鉴权失败（已自动恢复 Token，本次不重发）」；取消订单传 `recover=False`，只恢复凭证、不重试，结果仍按现有订单核对流程确认。
- **检漏**：整轮查询共用一次恢复（`_recover_auth`），本轮结束后由下一轮重新查询，不逐场地恢复。
- **配置同步**：`setup.sync_config()` 抛 `AuthRejected` 时同样走 `recover_auth(credential.token)`，随后用新凭证重查一次。
- 日志统一为 `[鉴权] <动作>鉴权失败，正在自动获取 Token` / `[鉴权] Token 恢复成功` / `[鉴权] Token 恢复失败：<原因>`；动作取「查询」「下单」「订单接口 <endpoint>」「检漏查询」「配置同步」。
- 采集端凭证捕获流程（`CollectorLink.request_refresh`）、单 Operation 调度架构与 14 次 / 8.7 秒 GET 限流、4s 下单最小间隔均不变。

## 6. 调度器

调度器借鉴周期控制系统：**全局同一时刻最多一个业务 Operation**。

```python
async def schedule():
    while True:
        await sleep_until_next_tick()          # 单调时钟 20Hz，跳过已错过周期
        self._collect_operation()              # 唯一回收点：收结果 → 交接 → 清理
        for task in registered:                # 更新优先级、处理停止与完成
            task.update_priority()
        if operations.occupied:  continue
        task = max(registered, key=priority)   # 相同优先级按注册顺序
        if task and task.priority > 0:  task.run()
```

- `run()` 同步、快速返回；耗时网络请求交给 Operation（`asyncio.Task`）异步执行，从启动到结果交接完成全程占用，不被抢占。
- **优先级只由 `update_priority()` 决定**：`start_operation()` 不改动优先级；任务是否注销只由自身 `finish()`（或停止请求）决定。`update_priority()` 与 `run()` 中的具体执行阶段解耦——优先级是时间的函数，`run()` 只按到期顺序推进阶段。
- 任务之间**不互相判断运行状态**，互斥只存在于订单层（`Booking.current_order`）。
- 调度器不针对具体任务写分支：新增任务只需实现 `Task` 接口并注册。

| 任务 | 优先级 | 行为 |
|---|---:|---|
| `ManualTask` (`manual:*`) | 100 | 注册后立即启动下单 Operation，完成后注销 |
| `AutoTask` (`auto:<venue>`) | 20 / **110** | 触发时刻前 `CRITICAL_LEAD`（120s）起为 110 并独占调度；此外为 20。停止或完成后为 0 |
| `RefreshTask` (`refresh:<venue>`) | 70 | 先探测一个场地，再逐场地刷新，完成后注销 |
| `OrdersTask` (`orders:*`) | 70 | 订单刷新/取消 Operation 完成后注销 |
| `LeakTask` (`leak:<venue>`) | 0 / 10 | 到达检查时刻为 10，等待下一轮期间为 0；仅羽毛球 |

**全自动临界阶段**（以 20:00:00 开放为例）：

```python
def update_priority(self):
    if self.completed or self.stop_requested:
        self.priority = 0
    elif now >= self.critical_start:          # trigger_dt - 120s，即 19:58:00
        self.priority = 110
    else:
        self.priority = 20

def run(self):
    if token_refresh_due:      start_operation(fetch_token)
    elif vid_pool_due:         start_operation(start_vid_pool)
    elif order_due:            start_operation(order)
    else:                      return        # 保持最高优先级，等待下一调度周期
```

- 19:58:00 起自动任务的优先级即为 110，高于其他任何任务；中间没有可启动的 Operation 时 `run()` 什么都不做，但优先级保持 110，调度器不会把执行权交给低优先级任务。
- 检漏等任务保持注册：在安全边界结束当前查询 Operation（Operation 是原子单位，从不中断），随后因优先级低于 110 而自行等待，直到自动任务结束、失败或被停止、释放执行权后重新获得执行机会。
- 已经发出的下单请求照常处理结果，不受临界阶段结束影响。

**执行权释放**：Operation 被回收后，同一 tick 的优先级计算立即重新选择任务。自动任务 `finish()`（下单成功或失败）、停止请求或异常终止都会使其不再注册，调度器随即按优先级选择其他任务（如检漏 10）。

**检漏并发与整轮进度**：一个检漏 Operation = 订单核对 + 逐目标日期一轮查询。每轮对**全部已配置场地**用 `asyncio.create_task` 同时发起查询、以 `asyncio.as_completed` 按完成顺序处理（不硬编码场地数量）；查询总量由 `utils/http.py` 的 14 次 / 8.7 秒 GET 共享限流约束。`LeakRound` 记录当前日期、场地总数、已完成、查询中、成功与失败，作为 `LeakState.round` 由 `leak_state()` 输出给前端。检漏不使用固定时间暂停：执行权统一由调度器分配。

**精确预约**：本次下单 Operation 内依次准备 VID、等待到 `trigger_at` 后发出唯一一次请求。若到达触发时刻才获得执行机会，记录 `自动模式: 错过触发时刻，本次取消` 并结束，不补单。日志记录计划触发、占用、VID 就绪、实际下单、返回与触发偏差。

**VID 池**：由 Engine 独立持有（`runtime.jobs.vid_running` 为唯一权威状态），不注册为任务、不参与排序，可与任意 Operation 并行。

## 7. 订单协调

- 全局唯一 `Booking.current_order`：同一时刻最多一笔订单处于"准备中/发送中/未确认"。
- 未确认订单在下单接口上**不重试**，必须先通过订单列表核对；核对完成前任何场馆都不能产生新订单（后到者收到 `busy` 并提示正在下单的场馆）。
- 订单结果不明确（超时、连接中断、响应无法判定）时标记 `unconfirmed`，用订单列表核对：找到即 `ok`，确认不存在才可重试。
- 程序重启不等于未确认订单失败；再次下单前必须核对真实订单状态。
- 取消订单先刷新、再校验状态、再提交，失败时返回"取消未确认，请刷新核对"。

## 8. 配置

- 主服务的 Linux 和 Windows 启动脚本从仓库根目录运行 `uv run --package badminton-server`，只同步主服务及其依赖。默认数据目录是脚本目录，监听回环地址；不覆盖现有配置。主服务写 `logs/debug.log`。若 `tailscale ip -4` 返回有效的 Tailnet IPv4，同时绑定该地址（不绑定 LAN 或通配地址）。Tailnet 只开放页面、静态资源、健康检查和只读状态；完整接口仅限回环。Tailnet 的访问策略由 Tailscale ACL 管理。
- 首次启动的 Collector 发现（`server.app.configure_collector`，在 `config.toml` 骨架初始化之后、`listeners.run()` 之前）：先用 `parse_device` 读取 `[device]`，`host` 已有值时直接沿用，不查询 Tailscale；否则执行 `tailscale status --json`，只取 `Peer` 中 `OS == windows`、`Online` 为 true 且带 Tailscale IPv4 的设备，按名称排序后用 `print` / `input` 展示清单，单设备请求 `[Y/n]` 确认、多设备按编号选择（0 跳过），确认后复用 `write_config` 只写 `[device] host` 与 `port`（8766），保留其它字段。Tailscale 未安装、未登录或无在线 Windows 设备时打印原因，主服务以采集端离线状态照常启动；非交互式启动不调用 `input`，直接带着已保存地址启动。设备在线只代表候选，实际连接以 `CollectorLink` 的 WebSocket 协议握手成功为准；后续启动沿用已保存地址与现有断线重连。不提供端口扫描、后台发现或自动切换。
- 采集端是 Windows 专用程序，数据目录由 `--data-dir` 指定（默认当前工作目录），写 `collector.log`。不需要配置文件，也不读取任何端口配置：mitm 127.0.0.1:8080、凭证接收 127.0.0.1:8765、设备通道 0.0.0.0:8766，与启动脚本 `start-collector.ps1` 的端口一致。设备通道由主服务经 Tailscale 主动拨号，采集端不获取自身地址、不做来源判断；8766 携带凭证与控制能力，必须由 Windows 防火墙与 Tailscale ACL 限制为可信设备访问。
- 主服务配置结构：`[user]`、`[order].token`、`[venues.<key>]`（`id`、`name`、`icon`、`offset_days`）、`[venues.<key>.auto]`（`slot_start`、`slot_end`、`save_order_at`、`court_no`、`daily_restart`）、`[venues.<key>.courts]`。
- `key` 只能是 `badminton` 或 `tennis`；场地编号与 ID 一律为字符串。
- 写入是"读 → 改 → 解析校验 → 原子替换"，并保留 mtime 以免触发二次热重载；写入失败不会留下半截文件。
- 只接受多场馆结构，旧版单场馆配置不迁移、不猜测。
- 热重载每 1s 检查 mtime，整棵 `Config` / `Venues` 一次替换；同一场馆 ID + 场地 ID 的查询结果与预约规则会被继承。
- 跨天时按场馆 `daily_restart` 决定是否启动全自动；网球默认关闭，未选目标场地时不启动。

## 9. 前端（`web/src`）

- `@heroui/react` v3 + Tailwind；`store.ts` 维护单一状态树，`/api/stream` 是唯一实时源，断线自动重连；页面首次加载拉取 `/api/state`。
- 顶部 `VenueTabs` 只切换页面显示的场馆，选择存在于该浏览器会话中，服务端不保存。
- 每个组件的请求都显式携带 `venue`；另一个场馆的 SSE 事件只更新后台数据。
- 场馆预约页（`Reservation.tsx`）的手动预约只有一条交互流程：刷新场地 → 可抢场地（`Availability`）→ 点击具体场地与时段 → `POST /api/reserve` → 注册 `ManualTask`。不提供场地/时段手工表单。
- 任务中心（`Tasks.tsx`）以全自动为最上方主面板；其下为检漏整轮进度（`并发查询中 done/total` 与场地总数、已完成、查询中、成功、失败）、任务调度面板与目标日期场地空闲概览。任务调度面板渲染 `jobs.scheduler.registered`（名称、ID、实时优先级、状态）、持有执行权与当前 Operation，VID 池单独展示，历史结果（`scheduler.results`）与注册任务分开显示。
- Vite 将页面构建到 `apps/server/src/server/web_dist`，静态资源随 Server wheel 分发，由 FastAPI 提供。

## 10. 已知边界

- 只服务单用户、单账号、单采集端；不做多用户、多机、队列、数据库或微服务。
- 普通故障用重启解决，不追求企业级高可用。
- 采集端与窗口操作只能在 Windows 实机验证。
