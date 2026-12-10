# 架构

主服务通过 WebSocket 主动连接 Windows Collector，通过共享 HTTP Session 访问预约平台。Collector 管理本地窗口与凭证采集，只依赖 `packages/protocol`。本机部署使用回环地址，分布式部署使用配置中的 Tailscale 地址。React 前端由主服务提供，使用 SSE 接收状态变化。

## 主服务模块

```text
server/
├── main.py                模块装配、启动配置与生命周期
├── app.py                 HTTP 路由、前端快照、SSE、自动退订计划注册
├── listeners.py           Web 绑定与浏览器启动
├── core/
│   ├── http.py           Session、接口限流、HTTP 状态与请求时间
│   ├── api.py            鉴权请求、预约业务、场地和订单更新
│   ├── auth.py           当前凭证、有效期、账号校验、合并刷新请求
│   ├── device.py         Collector 握手、断线重连与刷新事务
│   ├── vid.py            平台合法签发的验证凭证的有效期与所有权
│   └── scheduler.py      Task、优先级、完成结果、停止与等待
├── tasks/
│   ├── auto.py           冻结计划、临界阶段、预约与跨天启动
│   └── watch.py          检漏的一轮业务、目标日期与时段
├── data/
│   ├── models.py         场馆、场地、规则、计划、订单和 Result
│   ├── store.py          场馆、按日期的场地数据、订单和结果
│   └── config.py         TOML 的校验、原子保存与场馆配置同步
└── utils/
    ├── log.py            日志文件、缓冲区与增量读取
    └── time.py           本地日期、时段换算与可停止等待
```

`main.py` 显式装配依赖。Web 注册普通 `Task`，由 `Scheduler` 选择执行。业务函数通过 `ReservationAPI` 使用 HTTP、Auth、VID 与 Store。`AuthManager` 调用 `Device` 刷新凭证。公共模型与 Store 位于依赖底层。

## 状态与凭证

| 状态 | 归属 |
|---|---|
| 用户配置、日期偏移、跨天开关、待执行的自动退订计划 | `Config` |
| 当前场馆和场地、`availability[venue_id][date][court_id]`、订单列表与待确认订单 | `Store` |
| 就绪任务、当前执行者、停止信号、前端进度 | `Scheduler` |
| 最近任务的 `Result` | 写入 `Store.results`，与 `Scheduler.history` 共用一份记录 |
| 当前登录会话的完整凭证 | `AuthManager` |
| Collector 连接与在途刷新事务 | `Device` |
| HTTP Session 和请求预算、验证凭证池 | `HttpClient` 与 `VidPool` 分别持有 |

Collector WebSocket 协议沿用版本 2。`hello` 完成握手，`refresh_request` 和 `refresh_result` 用请求 ID 匹配，`credential_report` 独立上报。同一刷新事务允许先收到窗口结果或先收到凭证。刷新超时或断线时结束事务，重连后继续接收上报。

`AuthManager` 校验账号，原子更新完整凭证，并合并并发刷新。有效期优先取凭证中明确的过期时间，缺失时使用十分钟估计。无法通过重复上报延长同一 Token 的有效期。手动 Token 需要通过平台账号校验。前端只收到签发时间、是否设置等状态。

## 调度与业务流程

`Task` 通过 `id`、`name`、异步 `action`、`run_at`、`priority` 和可选 `interval` 描述工作。调度器在空闲时等待下个到期时刻或任务变更，按优先级选择已到期任务，同优先级按注册顺序执行。

| 优先级 | 工作 |
|---:|---|
| 50 | 自动预约临界阶段 |
| 30 | 定时退订 |
| 20 | 手动操作与配置同步 |
| 10 | 一轮检漏 |

全局只执行一个任务。一轮结束后从当前时间加上 `interval` 安排下一轮。停止会注销尚未运行的任务或唤醒正在等待的任务。已提交的 HTTP 请求自然结束，任务清理资源后才释放执行权。

- 自动预约冻结场地、日期、时段及触发时刻，在 T−15 分钟进入临界阶段，T−45 秒检查凭证并探测只读接口，T−30 秒准备预约所需资源，到达 T 才允许提交。错过触发时限则结束。创建计划时检查自动任务窗口与定时退订的冲突。独立的午夜调度读取各场馆的跨天开关，以本地日期和配置偏移创建计划。
- 检漏先刷新订单，再按配置筛选星期、场地、时段和时长。20 点前检查今天和明天，20 点后检查明天和后天，并跳过已有预约的日期和已开始的时段。同一日期并发查询，首个匹配场地触发一次预约。成功后结束任务，普通失败后继续下一轮。第 3 轮连续异常和恢复各记录一次。
- 定时退订登记在开场前 15 分钟。计划保存进 `config.toml`，启动与显式重载时恢复仍有效的计划并清理过期项。执行完毕后移除该计划。手动退订成功时同步清除对应的定时计划。

## HTTP、预约与订单

场馆接口共用 HTTP 会话和现有查询预算，成功预约后保留冷却。`Result` 统一为 `SUCCESS`、`AUTH_FAILED`、`NETWORK_ERROR`、`REJECTED` 或 `UNKNOWN`。明确鉴权拒绝可按请求性质恢复凭证并限次重试。已发送的写请求遇到超时、断线、服务端错误或结果不明时返回 `UNKNOWN`，由之后的订单刷新核对。正常成功的预约直接更新本地订单，等待常规同步补齐平台订单 ID。

`VidPool` 管理平台签发的合法验证凭证，按所有者启停，凭证到期后清理并且单次使用。当前缺少官方签发来源的集成。没有可用凭证时，手动、自动和检漏预约均在发送前返回失败。查询和退订走各自的正常接口。

## 配置、Web 与部署

- 持久化沿用 `config.toml` 的 `[device]`、`[user]`、`[order]`、`[venues.<key>]`、其子表及 `[auto_cancel]`。Web 修改经校验后原子替换文件。外部修改使用 `POST /api/config/reload`，主动查询场馆与场地使用 `POST /api/config/sync`。首次连接 Collector 后可生成业务配置。
- `GET /api/state` 返回页面所需的配置、场地、订单、任务、日志和设备状态。`GET /api/stream` 的首帧是完整快照，之后发送变化的模块、场地变化和增量日志。现有 `/api/jobs/{name}`、`/api/reserve`、`/api/orders`、`/api/token/fetch` 路由继续由 Web 层提供。Web 层转换内部 `Result` 与时间戳以兼容现有页面。
- 主服务可通过 `python -m server.main` 启动，原启动脚本使用的 `python -m server.app` 也可调用同一入口。Windows 托管随包分发的 `server/web_dist`，Linux 启动脚本会先构建前端。Collector 仍通过 Windows 脚本启动，安装与连通性操作见仓库部署指南。
