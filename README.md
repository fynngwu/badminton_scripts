# badminton_scripts

个人使用的场馆预约助手：从企业微信预约页面获取 Token，查询场地空闲情况，并在配置的触发时刻自动提交订单。目前支持**润杨羽毛球馆**与**欣园网球场**。

## 结构

两个独立程序，通过 WebSocket 通信，共用 `packages/protocol` 中的消息定义：

| 目录 | 程序 | 运行环境 |
|---|---|---|
| `apps/server` | 主服务：页面、预约任务、50ms 周期调度、验证码、订单、配置、日志 | 跨平台，Ubuntu 为主要开发与验证环境 |
| `apps/collector` | 凭证采集端：企业微信窗口刷新、mitmdump 托管、凭证上报 | 仅 Windows |
| `packages/protocol` | 两端共享的消息定义 | — |
| `web/` | 前端（React / TypeScript / Vite / HeroUI） | 构建产物由主服务提供 |

主服务不依赖 Windows 专属库，也不启动或感知 mitmproxy；采集端不读主服务的配置，也不保存凭证。详细职责与数据结构见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 主服务

### 安装

需要 Python 3.11 与 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync                                # 根目录：创建 .venv 并安装 workspace 全部成员
cp apps/server/config.example.toml config.toml
```

`config.toml` 位于**仓库根目录**，已被 Git 忽略。首次部署按示例修改后至少需要填写：

- `[user]`：`id`、`customer_id`、`name`、`tel`。
- `[order]`：`token` 留空，运行时由采集端或页面写入（只在内存中持有，不回写文件）。
- `[venues.<key>]`：`key` 只能是 `badminton` 或 `tennis`；`id`、`courts`、`auto` 见示例注释。
- `[device].authorized`：允许连接的采集端名称，留空表示拒绝所有采集端。

旧版单场馆配置不会自动迁移，需按 `config.example.toml` 手工整理。

### 启动

```bash
uv run --package badminton-server python -m server.app
```

服务监听 `0.0.0.0:8000`，浏览器打开 `http://127.0.0.1:8000`。不在 `uv run` 下启动时，需要自行把 `apps/server/src` 与 `packages/protocol/src` 加入 `PYTHONPATH`。

前端构建产物已提交（`web/dist`），直接启动即可；修改前端源码后需要重新构建（见下文）。配置保存后 1 秒内自动重载并广播到所有页面。

### HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 全量快照：`config`、`jobs`、`courts`、`logs`、`orders`、`order`、`device` |
| GET | `/api/stream` | SSE 实时事件：`snapshot`、`jobs`、`log`、`config.updated`、`orders.updated` 等 |
| PATCH | `/api/config` | 修改 `offset_days`、`token`、场馆预约偏好（请求体带 `venue`） |
| PUT | `/api/jobs/{name}` | 启停任务：`auto`、`refresh`、`leak`（网球不支持）、`vid` |
| POST | `/api/reserve` | 手动预约一次（请求体带 `venue`、`court_no`、`start`、`end`） |
| GET | `/api/orders` | 刷新并返回「我的预约」 |
| DELETE | `/api/orders/{order_id}` | 取消一笔预约 |
| POST | `/api/token/fetch` | 请求采集端刷新并上报新 Token |
| GET | `/api/device` | 采集端连接与凭证状态 |
| WS | `/api/device/ws` | 采集端连接（只允许一个已授权采集端） |

### 采集端

采集端只在 Windows 上运行。它负责三件事：托管 mitmdump，把企业微信预约页面的请求经本地代理转发并捕获 Token；在需要时切换到企业微信窗口发送刷新；通过 WebSocket 把凭证上报主服务，并响应主服务的刷新请求。

**前置条件**

- 企业微信 Windows 客户端已登录，预约页面 `reservation.sustech.edu.cn` 已打开。
- Clash Verge / Mihomo 处于**规则模式**，并且只把 `reservation.sustech.edu.cn` 转发到 mitmproxy（`127.0.0.1:8080`）。不要把所有系统代理都改到 8080。
- mitmproxy CA 证书已加入 Windows **Root** 存储区，并在安装后完全退出再重启企业微信。
- 自动刷新时不要锁屏。

**安装与运行**

```powershell
uv sync                       # 在仓库根目录执行，安装 apps/collector 的依赖
Copy-Item apps\collector\collector.example.toml apps\collector\collector.toml
uv run --package badminton-collector python -m collector.app
```

`collector.toml` 与 `config.toml` 互相独立，两个程序不共享配置文件。采集端的 `[mitm] host/port/inbox_port` 默认分别为 `127.0.0.1`、`8080`、`8765`。

**启动顺序**：主服务 → 采集端 → 在页面上点击「获取 Token」。

### 前端

```bash
cd web
npm ci
npm run build      # tsc --noEmit && vite build
```

`web/dist` 是主服务提供的唯一页面来源，构建产物与源码保持一致。

### 日常使用

1. 启动主服务与采集端，打开 Clash（规则模式）、登录企业微信并打开预约页面。
2. 浏览器打开 `http://127.0.0.1:8000`，点击「获取 Token」，确认 Token 已更新。
3. 顶部「🏸 羽毛球 | 🎾 网球」只切换**当前页面的显示场馆**；切换不会停止另一个场馆的后台任务，不同浏览器页面可以停在不同场馆。
4. 「刷新场地」查询空闲情况；「全自动」在配置的触发时刻提交一次预约；羽毛球另有「检漏」。
5. 「我的预约」统一展示所有场馆的订单，并写明场馆名称。

### 日志与诊断

- 运行日志：`logs/debug.log`（按天滚动），页面右侧同时显示最近日志。
- 诊断快照：`uv run --package badminton-server python -c "from server.diagnostics import snapshot; snapshot.main()"`，输出运行状态、采集端连接、可疑错误与近期阶段耗时；不上传，也不打印完整 Token。

## 版本管理

- 长期分支只有 `main`，直接在其上小步开发；提交信息即开发进度记录。
- 项目只维护三份文档：本文件、[AGENTS.md](AGENTS.md)、[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
