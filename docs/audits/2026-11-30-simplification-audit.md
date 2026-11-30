# 减法重构与前端架构升级：第一阶段审计

- 审计日期：2026-11-30
- 基线提交：`82f2afa`（`main`）
- 审计范围：当前仓库全部手写生产源码；测试、文档、生成产物、部署脚本单独统计
- 结论状态：只读审计，未修改任何生产代码
- 基线测试：`pytest -q` → **41 passed**（Python 3.11.18）

## 0. 结论先行

1. **当前后端生产代码为 4,826 物理行 / 3,821 有效行**，分布在 9 个 Python 文件；`engine.py`（1,766 行）和 `utils.py`（1,052 行）已经超过 800 行上限。
2. **25% 是可达成的**：保守可识别约 **1,200 行净减少**，目标降到约 **3,600 行**；完成模块归位与剩余简化后，合理落点约 **3,400–3,550 行**（净减 26%–30%）。
3. **40% 不建议作为本轮目标**：需要降到 2,896 行，意味着还要再删约 500–700 行。当前能继续删的只剩诊断、Windows 硬化、检漏/自动流程之一，属于用业务能力换行数，不符合“不删除必要保护”的约束。
4. 最大的三块真实减法来自：**旧配置迁移链路**（约 445 行）、**诊断上传链路收缩为命令行快照**（约 334 行后端）、**死代码/未消费 API 字段与 mitm 回退逻辑**（约 250 行）。
5. 前端 1,368 行（931 行 JS、183 行 CSS、147 行 HTML）单独统计。React 迁移的首要收益是消除手写 DOM/状态同步与通用控件，不承诺物理行数下降；预计落在 1,100–1,400 行。
6. 不建议用“拆文件”制造减行假象：本轮会把 `engine.py`/`utils.py` 中约 2,000 行**移动**到职责模块，移动不计入删除量，验收只认总行数与有效行数。

---

## 1. 当前代码量基线

### 1.1 统计口径

- **物理行数**：文件全部行数。
- **有效代码行数**：Python 用 `tokenize` 统计，排除空行、纯注释、模块/类/函数 docstring；HTML 分别统计 `<script>`、`<style>` 与页面结构。
- **函数/类数量**：Python AST 统计，包含方法、嵌套函数、dataclass 与 Pydantic 模型；前端按 `function` 声明和箭头函数统计。
- **异常处理数量**：`except` handler 数量，不是 `try` 数量。
- **依赖关系**：模块级 import；函数内 import 单独标注。
- 测试、文档、`fast_db.npz`、`web` 构建产物、PowerShell 部署脚本不混入后端目标。

复现命令：

```bash
git rev-parse --short HEAD
python -m pytest -q
wc -l app.py config_model.py diagnostics.py engine.py migrate_config.py \
  mitm_addon.py refresh_window.py state.py utils.py index.html
```

### 1.2 Python 生产代码

| 文件 | 物理行 | 有效行 | 函数 | 类 | except | 最长函数（行数） | 当前职责 |
|---|---:|---:|---:|---:|---:|---|---|
| `app.py` | 289 | 205 | 19 | 5 | 6 | `set_config` 27 | FastAPI/SSE 壳 |
| `config_model.py` | 342 | 253 | 18 | 0 | 2 | `migrate_text` 83 | 配置解析 + 旧配置迁移 |
| `diagnostics.py` | 477 | 372 | 25 | 0 | 9 | `render_markdown` 81 | 诊断采集/渲染/GitHub Issue |
| `engine.py` | 1,766 | 1,489 | 96 | 3 | 38 | `_leak_loop` 175 | 全部运行时业务 |
| `migrate_config.py` | 168 | 128 | 8 | 0 | 4 | `migrate` 47 | 旧配置迁移 CLI |
| `mitm_addon.py` | 177 | 128 | 9 | 0 | 5 | `_self_check` 48 | mitm 抓取插件/自检 |
| `refresh_window.py` | 328 | 281 | 19 | 0 | 17 | `refresh` 211 | Windows 窗口刷新 worker |
| `state.py` | 227 | 160 | 19 | 10 | 3 | `Jobs.start` 14 | 领域类型/运行状态/事件总线 |
| `utils.py` | 1,052 | 805 | 57 | 4 | 33 | `save_order_once` 56 | 配置写入/HTTP/验证码/窗口/mitm |
| **合计** | **4,826** | **3,821** | **270** | **22** | **117** | — | — |

补充：

- `try` 块 113 个，`except` handler 117 个，`raise` 50 处。
- `engine.py` 有 83 处日志调用（44 INFO / 33 WARNING / 3 ERROR / 3 EXCEPTION）；`utils.py` 29 处。
- `engine.py` 单文件占后端物理行的 36.6%，是当前最大的认知负担。

### 1.3 前端

| 指标 | 数值 |
|---|---:|
| `index.html` 物理行 | 1,368 |
| 非空行 | 1,277 |
| `<script>` 行 / 有效 JS | 1,033 / 931 |
| `<style>` 行 / 有效 CSS | 188 / 183 |
| HTML 结构行 | 147 |
| JS 函数 | 46 |
| 事件处理器（`addEventListener` / `onclick` / `onchange`） | 29 |
| `fetch` 调用 | 11 |
| `EventSource` | 1 |

前端当前是单文件手写 DOM：没有组件边界，没有类型约束，SSE 事件与 DOM 更新分散在 10 个监听器中，通用控件（按钮、卡片、下拉、Toast、日志面板）全部自写。

### 1.4 其他生产内容（不进入本轮 25% 口径）

| 类别 | 行数 | 说明 |
|---|---:|---|
| PowerShell/CMD 部署脚本 | 1,315 | `setup.ps1` 591、`uninstall.ps1` 351、`start.ps1` 242 等 |
| 测试 | 906 | 4 个测试文件；单独统计 |
| 文档 | — | `README_zh.md`、`GLOSSARY.md`、ADR、spec |
| 生成产物 | — | `fast_db.npz`、`logs/`、`__pycache__/`、`web/dist/` |
| 配置模板 | 69 | `config.example.toml` |

### 1.5 当前模块依赖

```text
app.py ──> engine.py ──> state.py ──> utils.py
  │            │             │           │
  │            ├──> config_model.py ─────┘
  │            ├──> utils.py
  │            └──> migrate_config.py（函数内 import）
  └──> diagnostics.py ──> engine.py / utils.py

utils.py ──> state.py（函数内 import，绕开循环）
```

问题不是“模块太少”，而是 **`engine.py` 同时承担配置、Token、mitm、VID、刷新、手动下单、自动模式、订单列表、检漏、日志、生命周期**；`utils.py` 同时承担配置写入、HTTP 客户端、验证码、窗口子进程、mitm 进程。两个文件都超过上限，且存在 `state -> utils -> state` 的隐式循环。

### 1.6 部署脚本观察（不计入后端 25%，但属于本次审计）

| 位置 | 观察 | 建议 |
|---|---|---|
| `setup.ps1:316-322` | 必需文件清单包含 `index.html`，并假设前端是根目录单文件 | React 迁移后改为检查 `web/dist/index.html`（或按构建产物方案调整）；同步更新错误提示 |
| `start.ps1:71-80` | `Get-NewestSourceTime` 只扫描根目录 `*.py` 与 `index.html` | 前端改为 `web/dist` 后，把 `web/dist/index.html`（或整个 `dist` 的 mtime）纳入重启判断；否则构建后 `start.ps1` 可能误判“已是最新” |
| `uninstall.config.ps1:24-26` | 注释写“`config.toml` 默认保留”，实际 `$RemoveConfigToml = 1`；`uninstall.ps1:326-336` 会删除配置与 Token | **默认改为 0**，或把注释改成“默认删除”；这是数据安全问题，优先修 |
| `start.ps1:82-99`、`stop.ps1:25-43` | PID + 可执行文件 + 命令行 + 启动时间三重校验 | 保留；这是避免误杀其他进程的必要保护 |
| `setup.ps1` 591 行 / `uninstall.ps1` 351 行 | 安装/卸载包含 uv、Clash、CA、bootstrap mitm 等一次性流程 | 本轮不拆；它们不属于预约运行时，且改动风险高。后续如要减法，单独建任务并做 Windows 实机验证 |

---

## 2. 参考项目研究结论

### 2.1 `workbuddy2api-panel`

审查基线：`bf96b35`（v1.15.2）。只读取源码与文档，没有复制任何 AGPL 代码。

| 观察点 | 实际实现 | 对本项目的取舍 |
|---|---|---|
| 前端栈 | React 19 + TypeScript + Vite 8 + HeroUI v3 + Tailwind v4 + TanStack Query/Router + motion + Gravity 图标 | 采用 React/TS/Vite/HeroUI/Tailwind/Gravity；**不引入 Router、Query、motion、Recharts**，本项目只有一页，SSE 已是实时源 |
| API 层 | `web/src/lib/api.ts`：统一 `api<T>()`、`ApiError`、401 事件、JSON 错误解析；路径统一 `/panel/api/` | 采用“一个 typed client + 一个错误类型”，不复制鉴权/401 逻辑（本项目无管理员密钥） |
| 查询层 | `web/src/lib/queries.ts`：集中 query key、轮询间隔、`refetchOnWindowFocus:false`、mutation 后 invalidate | 只借鉴“集中 key/集中刷新策略”；本项目用 SSE reducer，不引入 Query 缓存 |
| 公共反馈 | `web/src/components/Feedback.tsx`：`Loading`、`ErrorBox`、`Empty`、`BusyButton`、`Confirm` 统一状态 | 采用同样的职责划分，独立实现本地组件；用 HeroUI `Alert`、`Spinner`、`Skeleton`、`AlertDialog` |
| 外壳/控件 | `Shell.tsx` 用 HeroUI `Button`、`Drawer`、`Tooltip`、`Toast`、`Tabs`、`Card`、`Table` 等；页面只组合，不自写基础控件 | 采用同样的“组合 HeroUI”方式；场地选择器、时间下拉、订单表不再手写 DOM |
| 构建部署 | `web/` 构建到 `internal/panel/dist`，服务端嵌入并统一提供 `index.html`/`assets`，带 CSP、MIME 白名单、gzip、哈希缓存 | 采用 `web/` + `npm run build` + FastAPI 提供 `dist`；不复制 Go 的 gzip/CSP 实现，按本项目威胁模型只保留必要响应头 |
| AGENTS 约束 | 面板组件只用 `@heroui/react` v3；删功能必须前后端字段、迁移、测试、文档一起删 | 写入本项目 AGENTS：前端只用 HeroUI，不引第二套组件库；删除接口时前端/文档/测试同步删 |

关键源码位置：

- <https://github.com/yreidev/workbuddy2api-panel/blob/main/AGENTS.md>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/web/package.json>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/web/src/lib/api.ts>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/web/src/lib/queries.ts>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/web/src/components/Feedback.tsx>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/web/src/components/Shell.tsx>
- <https://github.com/yreidev/workbuddy2api-panel/blob/main/internal/panel/index.go>

### 2.2 `andrej-karpathy-skills`

审查基线：`2c60614`。其 `CLAUDE.md` 的四条原则与本任务一致：

- **Think Before Coding**：先说明假设、歧义与取舍，不替用户静默选择。
- **Simplicity First**：最少代码；不为单次调用建抽象；不为不可能场景加错误处理；200 行能写成 50 行就重写。
- **Surgical Changes**：只改必须改的；不顺手重构无关代码；发现死代码先报告，不擅自删除。
- **Goal-Driven Execution**：把任务转成可验证目标，循环到通过。

本审计据此把“删除/简化/重组”分开计量，并明确列出需要用户确认的假设。

---

## 3. 冗余代码清单

> 行数为物理行估算；同一行可能被多个条目覆盖，汇总时已去重。  
> “删除”= 从当前生产代码消失；“简化”= 保留行为但减少分支/状态；“移动”= 不计入删除。

### 3.1 旧配置迁移与历史兼容（最大块）

| ID | 位置 | 现状/证据 | 方案 | 预计 | 风险 |
|---|---|---|---|---:|---|
| A1 | `config_model.py:143-225`、`228-229`、`246-342` | `migrate_text`、分段扫描、逐行搬移、校验辅助函数共约 210 行；只服务旧版单场馆结构 | **删除**迁移能力；`parse_config` 只接受当前 `[venues.*]` 结构，非法配置直接报错 | -210 | 旧 `config.toml` 不再自动迁移；需确认本机配置已是多场馆结构 |
| A2 | `migrate_config.py:1-168` | 独立 CLI：备份、dry-run、校验、写回、rollback；与 A1 是同一能力的第二个入口 | **删除整个文件** | -168 | 失去手动迁移/回滚入口；git 历史仍可找回 |
| A3 | `state.py:16-20`；`engine.py:190-198`、`215-227`、`237` | `LEGACY_MIGRATION_ERROR`、`_migrate_legacy_config`、`reload_config` 中的 legacy 分支 | **删除**；配置解析失败只保留一条错误路径 | -32 | 旧配置会显示“配置无效”，而不是“可迁移” |
| A4 | `utils.py:94-102`、`105-115`、`158-169`、`260-271`、`280-283` | `court_order` JSON 数组兼容、`is_legacy_config`、写入前 legacy 拒绝、`resolve_token`（无调用者）、token 旧结构检查 | **删除**；`resolve_token` 本就是死代码 | -35 | 旧版前端写坏的 `court_order` 不再自动清洗 |
| A5 | `config_model.py:23-24` | `venue_name()` 无调用者 | **删除** | -2 | 无 |
| A6 | `config.example.toml:4`；`README_zh.md` 迁移章节；`GLOSSARY.md`「配置迁移」；`docs/adr/0003` | 文档仍描述自动迁移，与删除方案冲突；示例注释甚至写成“不会自动迁移”，与 ADR/README 矛盾 | **文档同步**：删除迁移章节与术语；新增 ADR-0004 说明“迁移已完成，代码不再保留” | 0（文档） | 文档未同步会造成行为误解 |

**小计：约 -447 行。**  
这是最有价值的一块：删除的是“一次性升级路径”，不是当前预约业务。前提是确认本机 `config.toml` 已是 `[venues.badminton]` / `[venues.tennis]` 结构；当前工作区没有 `config.toml`，无法代替用户确认。

### 3.2 诊断上传链路

当前诊断功能包含：采集 git/环境/运行态/mitm/日志 → 渲染 Markdown → 浏览器预览 → `gh issue create` 上传。它服务 Windows 实机排障，但对个人项目来说，**浏览器预览 + GitHub Issue + 本机安全校验**是额外的一整条链路。

| ID | 位置 | 现状/证据 | 方案 | 预计 | 风险 |
|---|---|---|---|---:|---|
| B1 | `diagnostics.py:55-451` | 约 400 行的采集/渲染/GitHub 建 Issue；`_safe` 对每个采集段做兜底；`gh` 权限/可见性检查 | **收缩为命令行快照**：只保留环境、运行态、最近日志、mitm 状态，输出 Markdown 到 stdout；删除 `preview`/`upload`/`check_repo`/`_create_issue`/`gh` 参数 | 约 -277 | 失去一键建 Issue；仍可手动粘贴报告 |
| B2 | `app.py:52-109` | `trusted_local`、回环/Host/Origin 校验、两个诊断 endpoint、`DiagnosticsUploadIn` | 随 B1 **删除** | -57 | 不再有浏览器诊断按钮；与 B1 同步 |
| B3 | `index.html:306-319`、`1014-1072` | 诊断预览面板、生成/创建 Issue、公开仓库提示 | 前端迁移时**不实现**；若保留旧页则删除 | -73（前端单列） | 诊断入口消失 |
| B4 | `app.py:271-289` | `SignalLoggingServer` 仅为记录退出信号，属于诊断增强 | **删除**，Uvicorn 默认行为足够 | -12 | 少一条退出信号日志 |
| B5 | `mitm_addon.py:123-170` | `_self_check` 自己实现“窗口刷新 + 3 秒等新 Token”，与 `fetch_token_via_window` 重复 | **简化**为调用共享的刷新/等待逻辑，保留 CLI 退出码 | -23 | 自检输出格式变化；Windows 实机需复验 |

**小计：后端约 -334 行；前端 -73 行单列。**  
如果选择**完全删除诊断功能**（不是收缩），后端可再省约 273 行，总计约 -607 行；但会失去 Windows 实机排障的主要入口。本审计推荐“命令行快照”而不是全删。

### 3.3 无调用者/未消费的接口与字段

| ID | 位置 | 证据 | 方案 | 预计 |
|---|---|---|---|---:|
| C1 | `config_model.py:23-24` | `venue_name` 无调用者 | 删除 | -2 |
| C2 | `utils.py:253-254` | `write_bool` 无调用者 | 删除 | -3 |
| C3 | `utils.py:260-271` | `resolve_token` 无调用者 | 删除 | -12 |
| C4 | `engine.py:708-710` | `refresh_running` 无调用者 | 删除 | -3 |
| C5 | `engine.py:526-529`；`app.py:226-228` | `/api/mitm/restart` 无前端/测试调用 | 删除 endpoint + `restart_mitm` | -8 |
| C6 | `engine.py:534-535`、`270` | `token_state` 只被 `job_states` 放进 `token` 键；前端从不读取 `jobs.token` | 删除 `token_state` 与 `token` 键 | -4 |
| C7 | `state.py:87-89`；`engine.py:23,133,239` 等 | `Session` 只有一个 `token` 字段，是单字段包装 | 改为 `self.token: str`，删除 `Session` | -7 |
| C8 | `state.py:152-153`；`engine.py:1125,1149-1150,1163,1283` | `AutoState.started_at/finished_at` 只被序列化，前端/诊断不消费 | 删除字段与赋值 | -9 |
| C9 | `state.py:182`；`engine.py:715,737` | `refresh_started_at` 只被序列化，前端不消费 | 删除字段、赋值、快照键 | -3 |
| C10 | `engine.py:1126-1128` | `auto_state.plan` 暴露冻结计划，但前端不读；计划本身仍由 `AutoState.plan` 驱动 | 删除快照中的 `plan` 展开 | -4 |
| C11 | `engine.py:1525-1528` | `leak_state.done_dates/pause_start/pause_end` 前端不读；暂停时间还被前端硬编码 | 删除快照字段；前端改为从配置/常量读 | -4 |
| C12 | `engine.py:250,255`；`utils.py:722` | `public_config.venues.category`、`BookingRules.to_dict.closed` 无前端消费者 | 删除未消费字段 | -3 |
| C13 | `engine.py:814-817` | `_refresh_courts` 只是 `gather` 的一行包装，调用一次 | 内联 | -3 |
| C14 | `state.py:193-194` | `VenueState.target_date` 无调用者；`Engine.target_date` 才是实际实现 | 删除 | -2 |
| C15 | `utils.py:249-250` | `write_int` 只是 `ConfigWrite` 包装，调用一次 | 用 `write_config(ConfigWrite(...))` 或保留；归入简化 | -3 |

**小计：约 -58 行**（C3 与 A4 重叠，汇总时只计一次）。  
这些都是确定可删的“无消费者”代码，不改变业务行为；C5/C6/C8–C12 需要前端同步删除字段，避免 API 契约残留。

### 3.4 重试、回退、防御性代码

| ID | 位置 | 现状 | 方案 | 预计 | 风险 |
|---|---|---|---|---:|---|
| D1 | `utils.py:885-937` | `kill_port_holder` 53 行：Windows `netstat` + Linux `lsof` + 强杀 | **删除**；端口被占用时启动失败并提示 `stop.ps1`/手动结束，符合普通故障重启原则 | -53 | 应用崩溃后残留 mitm 需用户手动清理；`start.cmd` 的进程树清理已覆盖大部分场景 |
| D2 | `engine.py:434-486` | `_ensure_mitm` 反复检查进程/端口、杀占用、3 秒等待、启动后再等 12 秒 | **简化**为“进程存活检查 → 启动 → 等端口最多 12 秒”，端口占用直接失败 | -25 | 少自动恢复；失败提示更明确 |
| D3 | `utils.py:951-975` | `build_mitm_cmd` 依次找 venv 的 `mitmdump.exe`、PATH、`python -m` | **固定** `.venv` 同目录 `mitmdump` 或 `sys.executable -m mitmproxy.tools.main dump`；找不到直接报错 | -17 | 非标准安装需手工修路径 |
| D4 | `utils.py:184-192` | `os.replace` 遇 `PermissionError` 重试 5 次（每次 0.1s） | **删除重试**，单次原子替换失败即报“文件被占用” | -7 | 编辑器短暂占用时保存失败更早暴露 |
| D5 | `utils.py:1037-1049` | `spawn_mitmdump` 对 `FileNotFoundError`/通用异常分别兜底 | 合并为一条错误日志；启动失败返回 `None` | -9 | 同 D3 |
| D6 | `utils.py:834-882` | 窗口刷新子进程监督：超时、kill、join、close、多段异常 | 保留硬超时与输入释放，合并重复清理分支 | -14 | Windows 实机需复验 |
| D7 | `refresh_window.py:104-314` | 211 行窗口操作，16 个 try/17 个 except，阶段日志很细 | **暂缓**；只删除重复的阶段日志/异常转述，保留 `BlockInput`/光标/焦点恢复 | -40 | 最近刚实机修复，优先保护，不宜第一轮大改 |
| D8 | `engine.py:753-795` | 探测失败 6 次退避 + 鉴权只恢复一次 | 保留探测，合并重复日志/分支；鉴权恢复一次即可 | -8 | 网络抖动下刷新成功率略降 |
| D9 | `engine.py:1304-1345` | `_order_api` 对 GET/POST 分别处理，鉴权失败重取 Token | 抽出统一“带鉴权重试一次”的分支 | -8 | 订单查询是核心，改动需测试 |
| D10 | `utils.py:274-318` | `fetch_token_via_window` 轮询/旧值判断/异常假定已发送 | 合并 token 读取与等待循环；保留“异常后仍检查新 Token”的不确定性保护 | -8 | Token 抓取是实机路径 |

**小计：D1–D6、D8–D10 约 -149 行；D7 另计 -40 行，暂缓。**  
D1–D3 是“普通故障可重启”的直接体现；D4 是 fail-fast；D7 因最近刚实机修复，标记为**低优先级/高风险**，不计入 25% 的硬承诺。

### 3.5 长流程与重复业务逻辑

| ID | 位置 | 现状 | 方案 | 预计 |
|---|---|---|---|---:|
| E1 | `engine.py:1566-1740` `_leak_loop` | 175 行：暂停、摘要、订单复核、日期过滤、预算、扫描、下单、结果回写、finally 清理 | 提取“确认未确认订单”“检查单日场地”“提交并记录”三个内部步骤；删掉 10 分钟摘要日志；简化重复的 `st.leak_msg` 赋值 | -45 |
| E2 | `engine.py:1165-1283` `_auto_loop` | 119 行：Token/VID/等待/下单/核对/finally 停 VID | 删除重复日志与只在结束时用一次的局部 `applied` 列表；保留计划冻结与“只提交一次” | -15 |
| E3 | `engine.py:967-1038` `_try_order` | 72 行：准备、发送、取消、异常、分类、落结果 | 将“异常→unconfirmed”和“正常分类”合并为一次结果映射；保留不确定订单保护 | -10 |
| E4 | `engine.py:1040-1053`、`1409-1427`、`1555-1564` | `_record_outcome`、`_apply_order_result`、`_leak_success` 三处回写订单结果 | 统一为 `settle_order(order, status, msg)`；`AutoState`/`leak_found` 只从这一处派生 | -15 |
| E5 | `engine.py:200-243` `reload_config` | 读文件、迁移、解析、错误处理、mtime、token 同步混在一起 | 删除迁移后缩为“读→解析→替换→清错”，错误只在真正失败时设置 | -10 |
| E6 | `engine.py:1093-1112` `_publish_order_result` | 事件发布外包一层 `try/except`；EventBus 自身不会因正常发布失败 | 删除这层吞异常，让入口统一处理 | -4 |
| E7 | `engine.py:385-410` `_watch_config` | 捕获所有异常后继续每秒轮询，可能掩盖编程错误 | 只捕获文件读取/解析错误；未知异常记录后退出监听，由重启恢复 | -3 |

**小计：约 -120 行。**  
这里的收益来自“合并同一业务结果的三次回写”和“删除重复日志/分支”，不是机械拆函数。E4 是关键：当前 `CurrentOrder.record`、`AutoState.applied`、`VenueState.leak_found` 三处保存同一笔订单的结果，容易出现一处更新、另一处过期。

### 3.6 诊断日志与状态展示

| ID | 位置 | 现状 | 方案 | 预计 |
|---|---|---|---|---:|
| F1 | `engine.py` 多处 | 44 条 INFO 中包含大量“启动/等待/结束/恢复”阶段行；每块场地刷新各一条 | 保留状态转换与失败原因；把重复阶段行降为 DEBUG 或删除 | -20 |
| F2 | `engine.py:1588-1590` | 检漏每 10 分钟打印“运行正常，累计查询 N 次” | 删除 `leak_summary_interval` 与摘要分支 | -5 |
| F3 | `utils.py:369-397` | `limited_get` 对每个 GET 打印发送/返回/字段详情 | 保留 warning/异常摘要；常规成功降为 DEBUG 或删除 | -8 |
| F4 | `refresh_window.py` | 每个阶段都打印耗时/累计/前台 HWND | 保留失败阶段与总耗时；删除正常阶段的重复行 | 已计入 D7 |

**小计：约 -33 行。**  
日志本身不占大量行，但 83 条调用降低阅读与排障信噪比；删除“正常路径复述”比删错误日志更有价值。

### 3.7 前端冗余（单独统计）

| ID | 位置 | 现状 | 方案 | 预计 |
|---|---|---|---|---:|
| G1 | `index.html:371-382` | `VERSION_ERROR` + `assertState` 兼容旧后端 | 前后端同版本部署后删除；快照不符合类型直接报错 | -12 |
| G2 | `index.html:838-844` | `loadConfig` 只是 `readState→applyConfig` 的包装，调用 2 次 | 合并到调用处/一个 `refreshState` | -6 |
| G3 | `index.html:993-1011` | `refreshOrders` 在两处设置 `ordersBusy=false` | 清理重复状态 | -3 |
| G4 | `index.html:417-445` | `fillTimeSelect` 手写 option 生成/保留旧值 | React 从 `rules` 派生 options，HeroUI `Select` 受控 | 迁移 |
| G5 | `index.html:533-696` | `renderFree`/`renderOccupied` 约 160 行字符串模板 + `escHtml` | 拆为 `Availability`/`Occupancy` 组件，用 HeroUI `Card`/`Button`/`Chip` | 迁移 |
| G6 | `index.html:341-353` | `state` 同时保存 config/jobs/courts/leak/order/planDirty，并靠 SSE 手工同步 | 单一 reducer + 事件归约；表单草稿独立 | 迁移 |
| G7 | `index.html:9-196` | 183 行自定义深色主题 CSS | HeroUI 主题 + Tailwind 工具类；只保留布局/日志滚动等少量样式 | 迁移 |

前端迁移的验收重点不是“行数更少”，而是：**不再有 `innerHTML` 拼接、不再有 29 个分散事件处理器、通用控件全部来自 HeroUI、SSE 状态更新集中在一个 reducer。**

---

## 4. 精简后的目标架构

### 4.1 架构原则

- **模块化单体**，不拆服务、不引入消息队列/数据库。
- **一个业务状态一个权威来源**：
  - 配置文件是配置的唯一权威；
  - `CurrentOrder` 是全局订单协调的唯一权威；
  - `Jobs` 是任务运行状态的唯一权威；
  - `schedules` 是场地刷新缓存的唯一权威；
  - SSE `snapshot` 是前端全量状态的唯一重置点。
- **HTTP 壳只做协议转换**：`app.py` 不出现验证码、窗口、订单 payload、配置文件格式。
- **外部平台适配集中**：HTTP/captcha/saveOrder/Windows/mitm 只在 `platform.py`。
- **不新增通用抽象**：不引入 `Manager`、`Coordinator`、`Service`、`Repository`、`Factory`、`Protocol` 层；如果需要拆分，按具体业务命名（`Booking`、`Automation`、`Courts`）。

### 4.2 目标模块

```text
web/ (React + TS + Vite + HeroUI)
        │  /api + /api/stream (SSE)
        ▼
app.py (FastAPI 壳：HTTP/SSE/静态文件)
        │
        ▼
engine.py (运行态与生命周期：配置、Token、mitm、VID、快照、任务表)
        │
        ├── booking.py    场地刷新、手动预约、当前订单、订单列表/取消/核对
        ├── automation.py 全自动、检漏
        ├── platform.py   外部 HTTP、验证码、saveOrder、Windows 窗口、mitm 进程
        ├── state.py      领域类型、VenueState、CurrentOrder、Jobs、EventBus
        └── config.py     config.toml 解析与原子写入
```

| 模块 | 唯一职责 | 明确入口 | 目标规模 |
|---|---|---|---:|
| `app.py` | HTTP 路由、请求模型、SSE 帧、静态页面 | `/api/*` | 200–260 |
| `engine.py` | 单例运行态、配置重载、Token、mitm/VID 生命周期、快照/任务状态 | `engine.*` | 400–520 |
| `booking.py` | 刷新、手动下单、全局当前订单、订单查询/取消/核对 | `booking.*` | 380–520 |
| `automation.py` | 自动计划、自动循环、检漏循环 | `automation.*` | 280–380 |
| `platform.py` | 所有外部 I/O：curl_cffi、验证码、saveOrder、Windows、mitm | 纯函数/小函数 | 450–620 |
| `state.py` | 数据类型、运行状态、任务表、事件总线 | dataclass / `Jobs` / `EventBus` | 160–220 |
| `config.py` | TOML 解析、配置原子写入 | `parse_config` / `write_*` | 150–220 |
| `diagnostics.py` | 可选：命令行诊断快照 | `python diagnostics.py` | 80–160 |
| `refresh_window.py` | Windows 窗口刷新 worker | 子进程 | 280–330 |
| `mitm_addon.py` | mitm 抓取/资料写入/自检 | mitm 插件 | 120–170 |

**说明：**

- `booking.py` / `automation.py` 如果需要共享状态，接收 `engine` 作为显式依赖（构造时注入或函数参数），不建全局单例、不建通用 `Service` 基类。
- `platform.py` 不读取 `Config` 全局，也不操作 `CurrentOrder`；只接收明确参数并返回明确结果。
- `state.py` 不 import `utils.py`；`Court`、`BookingRules` 等纯领域类型放到 `state.py` 或 `config.py`，消除当前 `state -> utils -> state` 循环。
- `engine.py` 仍然可以是 `Engine` 类，但只保留“运行态 + 生命周期 + 组合”；把长业务流程移到 `booking.py`/`automation.py`。
- 如果某个模块最终只有 100 行且没有独立语义，合并回去；不为“文件数整齐”拆。

### 4.3 状态归属

| 状态 | 权威来源 | 读写方 | 备注 |
|---|---|---|---|
| 用户/场馆/场地/偏好 | `config.toml` → `Engine.config` | `config.py` 解析；`engine` 重载 | Token 只暴露 `token_set` |
| 登录 Token | `Engine.token`（单字符串） | `engine.fetch_token`、`platform` | 删除 `Session` 包装 |
| 当前订单 | `booking.current_order` | manual/auto/leak 共享 | 创建检查不跨 `await` |
| 订单列表 | `booking.orders` + `orders_error` | `booking.refresh_orders` | 服务端是唯一事实源 |
| 场地刷新缓存 | `booking.schedules[(venue,date,court)]` | `booking.refresh` | 超过 400 条淘汰最旧 |
| 场馆运行态 | `state.venues[venue]` | `booking`/`automation` | 规则、刷新日期、检漏状态 |
| 任务运行状态 | `state.Jobs` | 所有后台任务 | 键 `(venue, job)` 或全局名 |
| 实时事件 | `state.EventBus` | `app.stream_ep` | 序号只用于去重/快照恢复 |
| 前端当前场馆 | `sessionStorage`（每标签页） | React `useVenueView` | 服务端不保存 |
| 前端全量状态 | SSE `snapshot` | reducer | 事件增量更新 |

### 4.4 前端架构

```text
web/
  package.json
  package-lock.json
  vite.config.ts
  tsconfig.json
  index.html
  src/
    main.tsx
    App.tsx
    index.css
    api/
      client.ts       # fetchJson / ApiError / 无重试写请求
      endpoints.ts    # state/config/jobs/reserve/orders/token
      types.ts        # Snapshot / Config / Job / Order / SSE 事件
    state/
      useAppStore.ts  # 单一 reducer：snapshot + 事件
      useVenueView.ts # sessionStorage 当前场馆
      useAutoPlan.ts  # 表单草稿/dirty/保存
    components/
      VenueTabs.tsx
      TokenBar.tsx
      ControlBar.tsx
      AutoPlanCard.tsx
      CourtPicker.tsx
      Availability.tsx
      Occupancy.tsx
      OrdersCard.tsx
      LogPanel.tsx
      Feedback.tsx    # Toast/Loading/Error/Empty/BusyButton
    lib/
      time.ts
      rules.ts
      format.ts
```

- **依赖**：`react`、`react-dom`、`@heroui/react`、`@heroui/styles`、`@gravity-ui/icons`、`tailwindcss`、`@tailwindcss/vite`、`vite`、`typescript`。不引入 TanStack Router/Query、motion、Recharts。
- **数据同步**：`EventSource("/api/stream")` 是唯一实时源。
  - `snapshot`：替换整个 store（含 config/jobs/courts/leak/order/orders/logs），重置 `lastLogSeq`。
  - 事件：`jobs`、`log`、`refresh.result`、`refresh.reset`、`config.updated`、`order.result`、`order.state`、`orders.updated`、`leak.found` 分别归约。
  - 断线：`EventSource` 自动重连；UI 显示“状态未实时同步”；重连后的 `snapshot` 自动校正。
  - 命令：`fetch` 只负责请求/错误，不把返回值当第二份状态源；以 SSE 为准。
- **状态**：不做全局 Context；`App` 持有 store，按页面区块传 props；表单草稿与服务器状态分离，避免 `planDirty` 这种手工同步。
- **HeroUI 复用**：`Button`、`Card`、`Input`、`Select`、`ListBox`、`Checkbox`、`Switch`、`Chip`、`Tabs`、`Table`、`Alert`、`Toast`、`Spinner`、`Skeleton`、`Modal`/`AlertDialog`。场地选择用 `ToggleButtonGroup` 单选；订单列表用 `Table`；空闲/占用用 `Card` + `Chip`。
- **构建部署**：
  - `npm ci && npm run build` → `web/dist/`；
  - FastAPI `app.mount("/assets", StaticFiles(...))`，`GET /` 返回 `web/dist/index.html`，`Cache-Control: no-store`；
  - Vite dev 用 `server.proxy["/api"] = "http://127.0.0.1:8000"`，SSE 走同一代理；
  - `web/dist` 是否入库见 §7 决策；推荐个人 Windows 部署机**提交构建产物**，避免运行时依赖 Node；构建产物不计入代码量。
- **独立统计**：前端源文件与构建产物单独列账，不混入后端 25%。

---

## 5. 预计可真实删除的代码量

### 5.1 后端

| 类别 | 预计物理行 | 性质 | 置信度 |
|---|---:|---|---|
| 旧配置迁移/历史兼容 A | -447 | 删除 | 高（需确认配置已升级） |
| 诊断上传链路后端 B | -334 | 删除/收缩 | 高 |
| 死代码/未消费 API 字段 C | -58 | 删除 | 高 |
| mitm/重试/回退 D（不含 D7） | -149 | 删除/简化 | 中 |
| 长流程/重复回写 E | -120 | 简化 | 中 |
| 日志 F | -33 | 删除/降级 | 高 |
| 窗口刷新 D7 | -40 | 简化 | 低（暂缓） |
| `SignalLoggingServer` B4 | -12 | 删除 | 高 |
| 自检复用 B5 | -23 | 简化 | 中 |
| 配置包装/依赖清理 | -15 | 删除 | 高 |
| **合计** | **约 -1,231** | — | — |

- 25% 目标：4,826 × 75% = **3,620 行**；上表约 -1,231（25.5%），落点约 3,595 行。
- 若完全删除诊断（而非收缩为 CLI），后端约 **-1,504 行**，落点约 3,322 行（-31.2%）。
- 若保留 `refresh_window.py` 不动，少 -40，约 -1,191（24.7%），需要从诊断全删或别处补 40 行。
- **40% 目标：2,896 行，需要 -1,930 行**；与上表差约 700 行。继续删只能动诊断全量、Windows 硬化、检漏/自动流程之一，属于削减真实能力，不建议。

### 5.2 移动 vs 删除

| 类型 | 预计行数 | 是否计入减法 |
|---|---:|---|
| 真正删除（迁移、诊断、死代码、回退） | 约 900–1,000 | 是 |
| 就地简化（长流程、字段、日志） | 约 200–300 | 是 |
| 合计 | 约 1,200–1,250 | 是 |
| 移动到 `booking.py`/`automation.py`/`platform.py`/`config.py` | 约 2,000–2,400 | **否** |
| 前端 React 重写 | 1,368 → 约 1,100–1,400 | 单独统计 |

### 5.3 前端

- 当前：1,368 物理行（931 JS / 183 CSS / 147 HTML），29 个事件处理器，11 个 `fetch`，无组件/类型。
- 目标：1,100–1,400 行 TSX/TS/CSS，预计物理行数**不一定下降**；但：
  - 通用控件由 HeroUI 提供；
  - 手写 `innerHTML` 与转义消失；
  - 状态同步集中到一个 reducer；
  - SSE/命令/类型有单一入口；
  - 组件可独立测试。
- 前端构建产物、依赖与迁移工作量单独统计，不与后端 25% 混算。

---

## 6. 必须保留的业务约束

这些约束在删除/简化时优先于行数目标：

1. **重复下单防护**：全局只有一个 `CurrentOrder`；manual/auto/leak 共用；创建检查与赋值之间不跨 `await`。
2. **未确认订单**：`saveOrder` 结果不明时标记 `unconfirmed`，不在下单接口重试；必须通过订单列表核对；核对完成前任何场馆不能产生新订单；空结果持续 10 秒才确认 `none`。
3. **取消是写操作**：`operatOrder` 不自动重发；取消结果不明时要求刷新订单核对。
4. **配置原子写**：读 → 改 → 解析校验 → 临时文件 → `os.replace`；内部写入保留 mtime，外部 mitm 写入更新 mtime；重复表头/非法内容拒绝写入。
5. **Token 与资料解耦**：签发响应只写 `[order].token`；资料响应只写 `[user]`，不得覆盖新 Token。
6. **外部超时**：`saveOrder` 6s、场地查询 4s、验证码 2s、窗口 worker 5s/7s；GET 全局限流 14 次/8.7s；curl_cffi 单例复用连接。
7. **Windows 输入资源释放**：`BlockInput` 必须释放，鼠标位置/原前台窗口恢复；窗口唯一、失败有阶段原因。
8. **场馆隔离**：任务键 `(venue, job)`；缓存键 `(venue, date, court)`；事件带 `venue`；网球不支持检漏；Token/验证码/订单协调全局共享。
9. **预约规则**：服务端 `getOrderTimeConfigList` 的 30 分钟网格、120 分钟上限、运营时段；未查询前用场馆默认值；网球 22:30–23:00 合法。
10. **自动计划冻结**：启动时冻结场馆/场地/日期/时段/触发时刻；运行期间改配置或切页面不影响本次计划。
11. **跨天自动启动**：按场馆 `daily_restart`；网球默认关闭；未选目标场地不启动。
12. **SSE 语义**：连接先发 `snapshot`；增量事件带 `venue`；日志有 seq 去重；慢订阅者用新 snapshot 恢复；断线自动重连。
13. **前端场馆视图**：每标签页用 `sessionStorage` 保存当前场馆；服务端不保存“当前场馆”。
14. **实机验证**：Linux 自动测试不能替代 Windows 实机；Token 刷新必须看到新值才算成功。

---

## 7. 分阶段重构计划

> 每个阶段完成后跑现有测试并记录累计变更；阶段之间不靠“拆 commit”规避预算。  
> 代码重构需用户确认后执行；仍以“净减少”为验收，不以“移动行数”充数。

### 阶段 0：确认与冻结（本次）

- 交付本审计；不修改生产代码。
- 需要确认：本机 `config.toml` 已是多场馆；诊断保留 CLI 还是全删；`web/dist` 是否入库；是否允许删除 `/api/mitm/restart` 与未消费字段；25% 是否作为硬目标。
- 冻结当前 API 语义与 41 个测试作为回归基线。

### 阶段 1：删除旧配置迁移（约 -447）

- 删除 `config_model.migrate_text` 及辅助函数、`migrate_config.py`、`LEGACY_MIGRATION_ERROR`、`is_legacy_config` 相关分支、`resolve_token`。
- `parse_config` 只接受当前结构；非法配置在入口报错。
- 更新 ADR-0003（标记 superseded）、新增 ADR-0004、更新 README/GLOSSARY/`config.example.toml`。
- 删除/调整迁移测试（测试单独统计）。
- 验证：`pytest -q`；手工用当前 `config.toml` 启动；`/api/state` 正常。

### 阶段 2：诊断收缩（后端约 -334；B4/B5 另计）

- `diagnostics.py` 改为命令行 Markdown 快照；删除 `preview/upload/check_repo/_create_issue`。
- 删除 `app.py` 的诊断 endpoint、`trusted_local`、相关 imports。
- 删除 `SignalLoggingServer`；保留 Uvicorn 默认生命周期日志。
- 前端迁移时不再实现诊断面板；若旧页暂留，先删对应 HTML/JS。
- 验证：`python diagnostics.py` 输出可读；`/api/state`/SSE/预约不受影响。

### 阶段 3：删除死代码与未消费字段（约 -58）

- 删除 C1–C15；同步删除前端对 `jobs.token`、`auto.plan`、`leak.done_dates` 等的读取（如果有）。
- 删除 `/api/mitm/restart`。
- 验证：41 个测试；手动触发 `/api/state`、任务控制、订单列表。

### 阶段 4：平台层 fail-fast 与简化（约 -149，D7 另计）

- D1–D6：端口占用直接失败、固定 mitm 启动命令、去掉配置写入重试、简化子进程监督。
- D8–D10：合并鉴权恢复/Token 等待分支；保留超时与不确定性保护。
- D7 暂缓；如做，单独一个阶段并做 Windows 实机复验。
- 验证：`start.ps1` / `stop.ps1` / `mitm_addon.py refresh`；日志出现明确的失败原因；无残留 mitm。

### 阶段 5：业务长流程简化（约 -120）

- E1–E7：提取检漏内部步骤、合并订单结果回写、删除重复日志/吞异常。
- 保留 `CurrentOrder`、未确认订单核对、自动计划冻结、检漏暂停/日期规则。
- 验证：`pytest -q`；重点跑 `test_unconfirmed_order_*`、`test_order_of_removed_venue_*`、`test_badminton_leak_*`。

### 阶段 6：模块归位（0 净变化，移动约 2,000 行）

- 按 §4.2 拆 `booking.py`、`automation.py`、`platform.py`、`config.py`；`state.py` 去循环依赖。
- `engine.py` 只留运行态/生命周期/组合；所有文件 <800 行，常规 200–500。
- 每次只移动一个职责，保持测试通过；禁止“先复制再删旧实现”长期双轨。
- 验证：`python -m compileall`、`pytest -q`、`ruff`（如保留）、启动/停止。

### 阶段 7：前端迁移（单独统计）

- 新建 `web/`，React 19 + TS + Vite + HeroUI + Tailwind；按 §4.4 实现。
- SSE/命令/类型/表单草稿/场地视图逐项对齐；保留所有 API 语义。
- `npm run build`；FastAPI 提供 `dist`；更新 `start.ps1` 的启动检查与 `setup.ps1` 的必需文件。
- 验证：页面功能逐项对照；SSE 断线重连；两个标签页不同场馆；Windows 实机预约/刷新/Token。
- 构建产物是否入库按阶段 0 决策执行。

### 阶段 8：收尾

- 用同一口径重算基线表：物理行、有效行、函数/类、except、依赖。
- 报告真实删除 vs 移动 vs 前端；更新 AGENTS.md、README、GLOSSARY、ADR。
- 若 25% 未达到，先审查是否有遗漏的删除项，不用拆文件/压缩格式补数。

---

## 8. 需要用户确认的决策

1. **旧配置迁移是否可删**：请确认 Windows 上的 `config.toml` 已经是 `[venues.badminton]` / `[venues.tennis]` 结构。若不是，本轮不能删 A1–A4。
2. **诊断功能**：推荐“命令行快照”；是否接受删除浏览器预览与一键 GitHub Issue？若保留完整诊断，25% 目标需要从别处补约 300 行。
3. **`web/dist` 是否入库**：推荐入库，保证 Windows 测试机 `git pull` 后无需 Node；代价是生成产物 diff 与仓库体积。若不入库，`setup.ps1` 需增加 Node/npm 构建步骤。
4. **是否允许 fail-fast 删除自动清理**：端口占用不再自动杀进程、mitm 启动不再多路径回退；普通故障由 `stop.ps1`/重启处理。
5. **是否接受 25–30% 而非 40%**：40% 需要削减真实能力；本审计建议以 25% 为硬目标、30% 为上限探索。
6. **前端是否不引入 TanStack Query/Router**：本项目单页 + SSE，建议只用 React/HeroUI；如果希望与参考项目完全同栈，需要额外依赖与缓存层，但不带来业务收益。

---

## 9. 更新后的 AGENTS.md 草案

> 以下是草案，待审计确认后再覆盖 `AGENTS.md`；保留现有 Git 工作流与 Windows 实机验证包要求。

```markdown
# badminton_scripts

## 项目定位

个人使用的轻量场馆预约助手：本机运行，通过企业微信预约页面获取 Token，查询场地并在开放时刻提交订单。技术栈固定为 Python 3.11 + FastAPI + React/TypeScript/Vite/HeroUI。

不追求企业级高可用。普通故障允许终止当前任务或重启程序；允许极低概率的可恢复故障，以换取代码简洁。禁止把项目改造成多用户、多机、队列、数据库或微服务系统。

## 设计原则

- 先删除，再简化，最后才重组；不为假想需求增加抽象、配置项、兼容层或状态机。
- 同一事实只保存一次；优先派生，避免重复缓存与手工同步。
- 每个业务操作有明确入口；每个业务状态有唯一权威来源。
- 不引入无必要的 Manager / Coordinator / Service / Repository / Factory；确需拆分时按具体业务命名。
- 外部边界集中校验；内部逻辑依赖明确的数据约束，不重复防御。
- 删除功能时前后端字段、接口、测试、文档一起删，不允许只隐藏 UI。

## 错误处理

- Fail Fast：内部不变量被破坏立即报错；不猜测、不修补、不静默恢复。
- 任务入口统一处理未知异常；普通任务失败时终止并记录明确原因；禁止吞掉异常后假装成功。
- 保留必要保护：重复下单防护、未确认订单核对、配置原子写入、外部请求超时、Windows 输入资源释放。
- 不为仅存在理论可能性的故障增加重试/回退分支；普通故障用重启解决。

## 文件与架构

- 手写生产源文件原则上不超过 800 行；常规模块 200–500 行。超过 800 行先审查职责混杂与冗余，禁止机械拆文件。
- 模块化单体；不拆服务、不加消息队列/数据库。
- 后端边界：
  - `app.py`：只做 HTTP/SSE/静态文件；
  - `engine.py`：运行态、配置重载、Token、mitm/VID、生命周期；
  - `booking.py`：刷新、手动预约、当前订单、订单列表/取消/核对；
  - `automation.py`：自动模式、检漏；
  - `platform.py`：外部 HTTP、验证码、saveOrder、Windows、mitm；
  - `state.py`：领域类型、运行状态、任务表、事件总线；
  - `config.py`：配置解析与原子写入。
- `state.py` 不反向依赖 `utils.py`/`platform.py`；`app.py` 不出现业务细节。
- 前端 `web/`：只用 `@heroui/react` v3 + Tailwind，不自写通用控件；SSE 是唯一实时源；构建产物由 FastAPI 提供。

## 变更预算

- Bug 修复：总变更 ≤100 行，净增 ≤30 行。
- 小型功能：总变更 ≤100 行，净增 ≤30 行。
- 中型功能：总变更 ≤200 行，净增 ≤60 行。
- 大型修改/重构：需用户明确批准；必须说明必要性，并以净减少或明确收益验收。
- 禁止通过拆分任务/commit 规避同一任务的累计预算；禁止格式压缩、代码迁移、改统计口径充数。

## 验证

- 后端：`python -m pytest -q`；改动入口/依赖时跑 `python -m compileall`。
- 前端：`cd web && npm ci && npm run build`；类型检查与构建必须通过。
- Windows 实机验证包按本文件既有要求交付：更新命令、操作步骤、日志观察、验收标准。
- 不以 Linux 自动测试替代 Windows 实机；Token 刷新必须看到新值才算成功。
```

---

## 10. 附录：审计证据与口径说明

- 基线提交 `82f2afa`；测试 41 passed；审计期间未修改生产代码。
- 行数命令：

```bash
wc -l app.py config_model.py diagnostics.py engine.py migrate_config.py \
  mitm_addon.py refresh_window.py state.py utils.py index.html
```

- 有效行统计脚本（Python）：

```python
import ast, io, pathlib, tokenize

src = pathlib.Path("engine.py").read_text(encoding="utf-8")
tree = ast.parse(src)
doc = set()
for n in ast.walk(tree):
    if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        if n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant) and isinstance(n.body[0].value.value, str):
            doc.update(range(n.body[0].lineno, n.body[0].end_lineno + 1))
code = set()
for tok in tokenize.generate_tokens(io.StringIO(src).readline):
    if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER):
        continue
    code.update(range(tok.start[0], tok.end[0] + 1))
print(len(code - doc))
```

- 参考项目只读审查，未复制 AGPL 代码；引用仅用于架构比较。
