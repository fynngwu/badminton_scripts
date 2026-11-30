# 0005: 固定周期单 Operation 调度替代任务级异步循环

## Status

Accepted

## Context

P5 之前每个后台任务持有一个长期 `asyncio.Task`，自动、检漏、刷新、手动预约各自轮询状态并互相判断对方是否运行。任务之间散落着互斥检查（`reserve_inflight`、`refresh_state()["running"]`、检漏等待其他任务结束），新增任务必须修改多处判断。预约请求对时序敏感，既不能被普通 50ms 调度精度限制，也不能让耗时网络请求阻塞事件循环。

## Decision

- 所有业务任务实现统一接口：`id`、`priority`、`update_priority()`、`run()`；`run()` 同步并快速返回。
- `Jobs` 以 `OrderedDict` 持有已注册任务。调度器按固定 50ms 周期更新全部任务优先级；全局唯一 `Operation` 空闲时选择**优先级最高**的任务执行 `run()`；相同优先级按注册顺序。
- 使用单调时钟 `sleep_until` 对齐周期；发生超时跳过已错过周期，不连续补跑。
- `Operation` 从启动到结果交接完成全程占用，自带 `owner`、`worker`、`label`；业务网络请求只在 Operation 内执行。任务停止先置优先级 0，等待当前 Operation 交接后注销。
- 自动预约在触发前 5 分钟提升到优先级 90；距触发 ≤200ms 时启动完整 Operation，Operation 内精确等待到触发时刻再下单，不受 50ms 周期限制。触发后保留 1 秒宽限期，使被 Operation 阻塞的任务仍能启动并记录迟到。
- VID 池由 Engine 独立持有，运行状态记在 `Jobs.vid_running`，不注册为调度任务。
- Token 获取不属于任务；鉴权失败在当前 Operation 内统一恢复。自动模式触发前主动获取 Token 与手动 Token 页面入口是既有性能行为，与按需鉴权恢复原则冲突，本次只记录不改。
- 端点 `/api/stream` 仅在状态变化时发布 `jobs` 事件，不每 50ms 推送。

## Consequences

- 新增任务只需编写业务逻辑、优先级计算和非阻塞 `run()` 并注册；调度器核心不变。
- 任务之间不再互相判断运行状态；订单保护保留在 `CurrentOrder`，由 `Orders` 负责。
- 执行权切换与 Operation 生命周期集中记录，前端可直接展示注册任务、优先级、选中任务与 Operation 归属。
- 单次刷新 Operation 仍包含探测与内部并发查询；这是一笔业务工作单元，未拆分成多个 Operation 以避免重复实现探测逻辑。其较长占用是已知权衡，高优先级任务需等待当前 Operation 安全完成。
