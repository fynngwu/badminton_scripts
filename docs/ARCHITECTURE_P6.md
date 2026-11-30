# P6 架构：固定周期单 Operation 调度

## 目标与原则

借鉴机器人实时控制系统的周期调度，建立**多任务注册、单 Operation 执行、50ms 周期调度、动态优先级、VID 独立运行**的统一架构。

- 任意时刻最多执行一个业务异步操作（全局唯一 Operation）。
- 调度器只做三件事：更新优先级、收集结果、选择最高优先级任务调用 `run()`。
- `run()` 同步、快速返回；耗时操作交给 Operation 异步执行。
- Operation 从启动到结果交接完成全程占用，不被抢占。
- 任务之间不互相判断运行状态；删除散落的互斥矩阵。
- Token 获取是公共鉴权恢复操作，不注册为任务。
- VID 池是独立共享资源，不参与调度排序。

## 目录结构

```
apps/server/src/server/
├── app.py                 # FastAPI HTTP/SSE/静态文件
├── engine.py              # 装配、配置、凭证、日志、生命周期
├── booking.py             # 公共查询/下单/订单/鉴权恢复
├── device.py              # 采集端链路
├── structures/
│   ├── common.py          # ReservationTarget
│   ├── config.py          # 用户配置
│   ├── job.py             # Task / Jobs / Operation / AutoPlan / 状态
│   ├── order.py           # Order / OrderAttempt
│   ├── settings.py        # 配置解析
│   ├── state.py           # Runtime 根节点
│   └── venue.py           # Venue / Court
├── tasks/
│   ├── scheduler.py       # 薄接口（兼容导入）
│   ├── auto.py            # AutoTask
│   ├── manual.py          # ManualTask
│   ├── leak.py            # LeakTask + TaskManager
│   ├── refresh.py         # RefreshTask
│   └── orders.py          # OrdersTask
├── utils/
└── diagnostics/
```

## 数据结构

```
Runtime
├── Config           # 用户配置
├── Venues           # 客观场地
├── Jobs             # registered / selected / results / operation / vid_running
├── Orders           # Booking.orders / current_order
└── states           # 各场馆任务阶段快照
```

- `Task`：`id`、`priority`、`update_priority()`、`run()`。
- `Operation`：`owner`、`worker`、`label`；`occupied` 覆盖启动到结果交接完成。
- `Jobs`：任务注册表为 `OrderedDict`，相同优先级按注册顺序选择；`selected` 是当前获得执行权的任务；`results` 是任务历史结果，与当前注册任务分离。
- `AutoPlan`/`ManualPlan`/`RefreshPlan` 是任务启动时冻结的参数快照。

## 调度器核心

```python
async def schedule():
    while True:
        await sleep_until_next_tick()      # 单调时钟 20Hz，跳过已错过周期
        for task in jobs.registered.values():
            task.update_priority()
        operation.collect_result()
        if operation.occupied:
            continue
        task = highest_priority_task()      # 优先级最高；相同优先级按注册顺序
        if task is not None and task.priority > 0:
            task.run()
```

调度器不等待业务网络请求，不针对具体任务写分支，不因新增任务而修改核心逻辑。

## 任务优先级

| 任务 | 优先级 | 行为 |
|---|---:|---|
| ManualTask | 100 | 注册后立即启动下单 Operation，完成后注销 |
| AutoTask | 0 / 90 | 触发前 5 分钟关键窗口内提升到 90 |
| RefreshTask | 70 | 刷新完成后注销 |
| OrdersTask | 70 | 订单查询/取消 Operation 完成后注销 |
| LeakTask | 0 / 10 | 到达检查时刻提升到 10，等待期间为 0 |
| 空闲 | 0 | 不参与执行 |

## 精确预约

普通调度精度为 50ms，实际下单请求不受此限制。AutoTask 在剩余时间 ≤200ms 时启动完整 Operation，Operation 内用 `asyncio.sleep(min(remain, 0.5))` 精确等待到触发时刻后发出下单请求。触发后保留 1 秒宽限期，使被其他 Operation 阻塞的任务仍能启动并记录迟到。Operation 全程占用，事件循环、VID 池、网页服务与日志继续运行。

记录：计划触发时间、Operation 占用时间、实际下单时间（`record["sent_at"]`）、返回时间（`record["returned_at"]`）、触发偏差。因其他 Operation 占用错过时刻时记录迟到；是否继续下单沿用既有业务语义，不擅自修改。

## Token 冲突记录

P6 按需鉴权恢复原则与两项既有性能行为冲突，**本次不修改这些行为**：

1. 自动模式在触发前 `token_refresh_lead_sec`（默认 120 秒）主动获取 Token：进入关键窗口时以 WARNING 记录冲突。
2. 前端手动获取 Token 页面入口：Engine 初始化时以 WARNING 记录冲突。

订单接口鉴权失败恢复统一走 `_order_api` → `fetch_token` → 重试；场地查询鉴权失败走 `probe_then_refresh` → `fetch_token`。未确认订单先核对真实订单状态，禁止盲目重复提交。

## VID 池

`VidPool` 由 Engine 持有，`runtime.jobs.vid_running` 是唯一权威运行状态。不注册为调度任务，不参与优先级排序，可与任意业务 Operation 同时运行。保留原池大小、错峰、验证码获取与补充策略；`start()` 幂等，`stop()` 清理 worker。

## 前端状态

`/api/state` 的 `jobs.scheduler` 提供：已注册任务及优先级、当前选中任务、当前 Operation 所属任务与操作内容、任务最近结果。`Controls.tsx` 展示这些信息；仅当状态变化时通过 SSE 发布 `jobs` 事件，不每 50ms 推送。

## 已删除的旧机制

- `TaskName` / `JobKey` / `job_key` / `TaskRegistry` 及每任务一个 `asyncio.Task` 的启动方式。
- `automation.py` 与 Auto/Leak 的异步循环。
- 任务间互斥：`reserve_inflight`、`start_verify`、`_blocked_by_previous_order`、检漏对刷新/自动任务的状态检查。
- 旧的 `current_order` 与共享可变 `record` 混用结果；任务历史结果改由 `Jobs.results` 持有。

## 验收命令

见交付说明中的 Windows 实机验证包。Linux 侧只做 `compileall`、服务启动、`/api/state` 字段检查与日志检查，不宣称真实预约成功。
