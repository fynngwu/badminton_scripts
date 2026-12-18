# 场馆预约助手

## 1. Windows 本地部署

### 环境准备

- Windows 10 / 11
- Git
- 企业微信（已登录）

无需手动安装 Python、uv、Node.js 和 npm。

### 启动前准备

1. 登录企业微信。
2. 在企业微信中只打开一个预约窗口，停留在「场地预约」首页（显示场馆列表）。
3. 可以最小化窗口。查看订单或场馆详情后，请返回首页。

采集端只向当前页面后台投递 F5，不会切换页面或将窗口置前。停留在「我的」、订单详情或场馆内的场地列表时，刷新可能无法获取 Token。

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
- 检测并安装 Microsoft Visual C++ 2015–2022 运行库（缺失或版本过旧时经管理员授权静默安装）。
- 安装项目依赖。
- 启动 Server 和 Collector。
- 自动打开浏览器。
- 自动获取凭证并生成场馆配置。

网页地址：http://127.0.0.1:8000/

日常双击 `start.cmd` 启动，保持企业微信预约窗口开启。启动窗口显示环境准备和依赖同步进度，服务就绪后自动退出，托盘和服务独立运行。启动失败时窗口会暂停并显示错误。
再次双击会结束当前项目目录的旧实例并重新启动，正在运行的任务会中断。采集端准备完成后才会启动主服务，两者连接成功后自动打开网页。
首次安装时请确认根证书、Visual C++ 运行库及 Windows 管理员授权。运行库提示需要重启时，请重启系统后再次启动。

双击系统托盘中的「场馆预约助手」图标可打开网页。右键菜单提供「打开网页」「查看日志」「退出程序」。
关闭网页不影响后台运行。「查看日志」打开 `logs` 目录。「退出程序」同时关闭 Server、Collector 和托管的 mitmdump。

运行日志保存在 `logs/debug.log` 和 `collector.log`，启动及更新日志保存在 `logs/launcher.log`。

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

### Windows 单机部署

使用本机浏览器进入「系统设置 → 程序更新」。程序启动时及每隔 30 分钟检查 `origin/main`，显示当前及最新 Git 提交号。
自动更新默认开启。有预约任务时每 30 秒检查任务是否结束，等待期间不重复请求远端。版本检查失败后 30 秒重试。
「更新并重启」会立即检查远端，如有更新会中断任务。手动与自动更新都先退出服务，再执行快进更新并通过 `start.cmd` 重启托盘及服务。
请保持在 `main` 分支并先处理本地代码修改。Pull 失败时会显示原因并重新启动原版本，配置、日志和运行数据保留。本轮暂停自动安装，手动重试仍可用。

### 其他部署方式及手动更新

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
- Token 获取失败：确认企业微信已登录，只打开一个预约窗口并返回「场地预约」首页，再试一次。若仍失败，检查 `collector.log` 是否显示 Local Capture 就绪。若启动报错，检查 Windows 管理员授权和 mitmproxy 根证书。
- 场馆配置未生成：在网页系统设置中重新获取 Token 或同步配置。
- Python 环境异常：重新运行启动脚本，自动修复环境。
- 端口占用：单机启动只清理能确认归属的旧实例。如果端口仍被占用，按提示核对 PID。进程提前退出和就绪超时的具体信息请查看 `logs/launcher.log`。

Server 日志：logs/

Collector 日志：collector.log

健康检查：http://127.0.0.1:8000/api/health

## 6. 移除 mitmproxy 证书

如需卸载 mitmproxy 证书，请在 Windows 证书管理器中单独删除。
