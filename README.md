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

从 `server.zip` 解压进入解压目录。需要 Python 3.11 和可访问的 Python 包源；应用、Protocol 和前端已打包，部署不需要 Node.js、uv 或开发仓库。只在首次部署时复制配置模板，升级时保留自己的数据目录。

**Ubuntu / macOS**（一些 Ubuntu 安装需要先安装对应 Python 3.11 的 venv 支持，例如 `python3.11-venv`）：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install --find-links wheels badminton-server==0.1.0
mkdir -p data
cp -n config.example.toml data/config.toml
# 按下方说明编辑 data/config.toml，再启动
.venv/bin/python -m server.app --data-dir data
```

**Windows PowerShell**：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --find-links wheels badminton-server==0.1.0
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\config.toml)) { Copy-Item config.example.toml data\config.toml }
# 按下方说明编辑 data\config.toml，再启动
.\.venv\Scripts\python.exe -m server.app --data-dir data
```

在 `config.toml` 中填写 `[user]` 的 `id`、`customer_id`、`name`、`tel`，`[order].token` 留空，由采集端在运行中提供。只支持 `badminton` 和 `tennis` 两类场馆；根据模板检查 `id`、`courts`、`auto`。旧版单场馆配置不会自动迁移。

默认监听 `127.0.0.1:8000`，浏览器打开 `http://127.0.0.1:8000`；可用 `--host`、`--port` 覆盖。跨机器连接按下文配置 Tailscale。`--data-dir` 优先于 `SERVER_DATA_DIR`，都未指定时使用当前目录。配置保存后约 1 秒内自动重载并广播。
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

## 采集端（仅 Windows）

从 `collector.zip` 解压进入解压目录。使用 64 位 Python 3.11，安装时需要访问 Python 包源。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --find-links wheels badminton-collector==0.1.0
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\collector.toml)) { Copy-Item collector.example.toml data\collector.toml }
# 编辑 data\collector.toml 中的 [device].server，按下文填写地址
.\.venv\Scripts\python.exe -m collector.app --data-dir data
```

`--data-dir` 优先于 `COLLECTOR_DATA_DIR`，都未指定时使用当前目录。采集端有自己的 `collector.toml`，不读取主服务配置。`[mitm].host/port/inbox_port` 默认分别为 `127.0.0.1`、`8080`、`8765`，确保两个本地端口未被占用。

**企业微信准备**

- 用运行采集端的 Windows 用户登录企业微信，打开预约页面 `reservation.sustech.edu.cn`；自动刷新时不要锁屏。
- Clash Verge / Mihomo 使用**规则模式**，只把 `reservation.sustech.edu.cn` 转发到采集端本机的 mitmproxy（默认 `127.0.0.1:8080`），不要把整个系统代理改到 8080。
- 首次启动采集端会生成该 Windows 用户的 mitmproxy CA。在同一用户下把 `%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer` 导入 Windows 的「受信任的根证书颁发机构」（Root，优先当前用户），然后完全退出并重启企业微信。不要分发含私钥的 CA 文件，也不要把证书用于其他站点。

## Tailscale 双端配置与实机验收

1. 两台机器加入同一个 tailnet，并通过 Tailscale 的访问策略将主服务 TCP 8000 限制给采集端和需要使用页面的设备。应用层没有独立鉴权，不要把端口转发到公网或暴露给不受信任的设备。用主服务机器上的 `tailscale ip -4` 查看其地址。
2. 启动主服务时加 `--host <主服务的 Tailscale IP> --port 8000`（PowerShell 与 Ubuntu 都适用；把占位符换成实际地址）。Windows 的 `collector.toml` 在 `[device]` 下填 `server = "100.101.102.103:8000"`（示例 IP，也可用主服务的 MagicDNS 名称）。不填 `/api/device/ws`；采集端会拼接该路径并主动连接。`name` 只用于界面与日志，不是访问凭据。
3. Windows 上确认 `tailscale ping <主服务地址>` 及 `Test-NetConnection <主服务地址> -Port 8000` 通过。在浏览器打开 `http://<主服务地址>:8000`，也可访问 `/api/state` 检查快照。
4. 启动采集端，在页面点击「获取 Token」。确认企业微信窗口确实刷新、采集端捕获并上报、主服务显示更新成功；若要核验 Token 是否可用，先手动刷新场地，不必提交订单。
5. 正常退出采集端，确认页面显示离线，并确认本机 mitmdump 与 inbox 监听已释放。重启采集端后临时断开其 Tailscale 连接，待主服务识别断线后恢复网络，确认采集端无需重启即可重连。再在刷新中断网，确认本次操作结束并提示失败；重新打开页面应与主服务状态一致。

## 日常使用

1. 启动主服务与采集端，打开 Clash（规则模式）、登录企业微信并打开预约页面。
2. 浏览器打开 `http://127.0.0.1:8000`，点击「获取 Token」，确认 Token 已更新。
3. 顶部「🏸 羽毛球 | 🎾 网球」只切换**当前页面的显示场馆**；切换不会停止另一个场馆的后台任务，不同浏览器页面可以停在不同场馆。
4. 「刷新场地」查询空闲情况；「全自动」在配置的触发时刻提交一次预约；羽毛球另有「检漏」。
5. 「我的预约」统一展示所有场馆的订单，并写明场馆名称。

## 日志与诊断

- 主服务日志为其数据目录下的 `logs/debug.log`，采集端日志为其数据目录下的 `collector.log`；按天滚动，主服务页面右侧显示最近的主服务日志。
- 实时状态看页面或 `/api/state`。在主服务的数据目录用同一个虚拟环境的 Python 执行 `python -m server.diagnostics.snapshot`，可检查本地配置和近期日志（诊断进程不会连接正在运行的主服务）。

## 从源码开发

```bash
(cd web && npm ci && npm run build)
uv sync --python 3.11
uv run --package badminton-server python -m server.app --data-dir /path/to/server-data
```

前端构建产物位于 `apps/server/src/server/web_dist`。在发包机执行 `uv build --no-sources --wheel <package-dir> --out-dir <staging>`，分别构建 `packages/protocol`、`apps/server` 和 `apps/collector`。每个 zip 内的 `wheels/` 只放对应应用和 Protocol 的 wheel，根目录放对应的配置示例及本说明；第三方依赖由 wheel 声明，部署时由 pip 安装。

## 版本管理

- 长期分支只有 `main`，直接在其上小步开发；提交信息即开发进度记录。
- 项目只维护三份文档：本文件、[AGENTS.md](AGENTS.md)、[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
