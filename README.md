# 场馆预约助手

## 1. Windows 本地部署

### 环境准备

- Windows 10 / 11
- Git
- 企业微信（已登录）

无需手动安装 Python、uv、Node.js 和 npm。

### 启动前准备

1. 登录企业微信。
2. 在企业微信中打开场馆预约页面，进入场地预约列表。
3. 保持预约窗口打开，可以最小化，但不要关闭。

采集端需要通过企业微信预约窗口获取和刷新 Token。

### 安装与启动

```powershell
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
.\start.cmd
```

采集端使用 mitmproxy Local Capture，只采集企业微信 `WXWorkWeb.exe` 访问预约网站的流量，无需配置系统代理。Windows 重定向器通过随 mitmproxy 分发的 WinDivert 工作，需要管理员权限。看到 Windows 管理员授权提示时，允许重定向器启动。

HTTPS 采集需要信任本机的 mitmproxy 根证书。首次启动时，脚本会在征得同意后申请管理员权限，把证书安装到 Windows 本机的受信任根证书存储。已受信任的证书会直接复用。

启动脚本自动完成：

- 安装 uv 和 Python 3.11。
- 检测并修复 Python 环境。
- 安装项目依赖。
- 启动 Server 和 Collector。
- 自动打开浏览器。
- 自动获取凭证并生成场馆配置。

网页地址：http://127.0.0.1:8000/

运行期间保持两个终端及企业微信预约窗口开启。

停止服务时，在两个终端分别按 Ctrl+C。

## 2. Ubuntu + Windows 分布式部署

Windows 运行 Collector，Ubuntu 运行 Server，两台设备通过 Tailscale 连接。

### Windows 采集端

安装 Git、企业微信和 Tailscale。

登录企业微信并打开场馆预约页面，然后执行：

```powershell
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
.\start-collector.cmd
```

授权流程与 Windows 本地部署相同。保持采集端和企业微信预约窗口运行。

### Ubuntu 服务端

安装系统依赖：

```bash
sudo apt update
sudo apt install -y git curl nodejs npm
```

安装 Tailscale，确保两台设备加入同一网络。

```bash
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
bash start.sh
```

根据提示选择 Windows 采集端设备。

网页地址：http://127.0.0.1:8000/

通过 Windows 防火墙和 Tailscale 访问控制，
仅允许 Server 访问采集端的 8766 端口。

## 3. 配置文件

Server 自动生成 config.toml，无需手动填写业务配置。

Windows 本地部署：

```toml
[device]
host = "127.0.0.1"
port = 8766
```

分布式部署时，host 为 Windows 采集端的 Tailscale IP。

如需重新选择采集端，清空 host 后重启 Server。

配置文件与运行日志不会提交到 Git。

## 4. 更新程序

停止正在运行的服务，在仓库目录执行：

```bash
git switch main
git pull --ff-only origin main
```

重新执行对应的启动脚本即可。

### 前端构建

修改 `web/src` 后，使用 Node.js 20.19+（20.x）或 22.12+，在仓库根目录依次执行以下命令：

```sh
cd web
npm ci
npm run build
```

构建先检查 TypeScript 类型，再重新生成 `apps/server/src/server/web_dist/`。Windows 启动脚本直接使用该目录，提交前端源码时请一并提交生成的产物。

## 5. 常见问题

- 启动时连接采集端失败：采集端可能尚未完成启动，Server 会自动重连。
- Token 获取失败：检查企业微信是否登录、预约窗口是否打开，以及 `collector.log` 是否显示 Local Capture 就绪。若启动报错，检查 Windows 管理员授权和 mitmproxy 根证书。
- 场馆配置未生成：在网页系统设置中重新获取 Token 或同步配置。
- Python 环境异常：重新运行启动脚本，自动修复环境。
- 端口占用：采集端启动脚本会自动清理 8765、8766 端口。

Server 日志：logs/

Collector 日志：collector.log

健康检查：http://127.0.0.1:8000/api/health

## 6. 移除 mitmproxy 证书

如需卸载 mitmproxy 证书，请在 Windows 证书管理器中单独删除。
