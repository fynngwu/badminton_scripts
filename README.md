# Badminton Scripts

## Requirements

- Ubuntu with Bash and curl, or Windows with PowerShell. The launchers manage Python and dependencies with uv.
- Internet access on first startup or when dependencies change.
- Tailscale installed and signed in on the Server machine (Linux or Windows) and on the Collector machine (Windows), in the same tailnet. The Server machine needs the `tailscale` command on `PATH` to discover the Collector.
- Clash Verge Rev installed and configured on the Collector machine.
- Access control, required because port 8766 carries credentials and window control:
  - Windows firewall on the Collector machine: allow inbound TCP 8766 only from trusted addresses, never from the LAN.
  - Tailscale ACL: allow only the Server device to reach the Collector device on TCP 8766.

## Server (Linux)

```bash
./start.sh
```

The first start looks up the Windows device on Tailscale and asks you to confirm it as the Collector, then saves it in `config.toml`. Later starts reuse the saved address and connect to the Collector automatically. See [Configuration](#configuration).

## Server (Windows)

```powershell
.\start.cmd
```

It prompts for the Collector on the first start exactly like the Linux launcher.

## Collector (Windows)

Prerequisite: install and configure **Clash Verge Rev** yourself. The launcher does not install it.

Double-click `start-collector.cmd` in the project root, or run it from a terminal:

```powershell
.\start-collector.cmd
```

The launcher checks the real state of each step, so repeated runs only do the work that is still missing:

1. Requires Clash Verge Rev and stops with a clear message when it is absent.
2. Installs uv into `%USERPROFILE%\.local\bin` with the official installer when needed, then adds that directory to the user PATH and to the current process PATH.
3. Runs `uv python install 3.11` and `uv sync --package badminton-collector`, letting uv decide what to install or update.
4. Frees the Collector ports (8080, 8765, 8766). Processes left over from this project are stopped; any other program holding one of these ports stops the launcher with its name and PID.
5. Generates the mitmproxy CA into `%USERPROFILE%\.mitmproxy` when missing. The first time it is trusted, the launcher explains its purpose and asks for confirmation; only then does it request administrator rights and add the certificate to `LocalMachine\Root` with `certutil`.
6. Injects the reservation proxy and rule into the Clash Verge global script `profiles\Script.js`. Existing proxy settings and script logic are preserved, the original file is backed up on first use, and Clash Verge restarts only when the script actually changed.
7. Runs the Collector in the foreground. The Collector starts and stops mitmdump itself, needs no configuration file, and uses the fixed ports above: mitmproxy on `127.0.0.1:8080`, credential inbox on `127.0.0.1:8765`, and the device channel on `0.0.0.0:8766` for the Server to dial over Tailscale. Press `Ctrl+C` to stop it.

Port 8766 carries credentials and window control, so restrict it with the Windows firewall rule and tailnet policy from [Requirements](#requirements); the Collector itself does not filter peer addresses.

The first run needs administrator rights for step 5 only. Approving continues in a new elevated window, where the Collector also runs.

To undo the Clash change, run:

```powershell
.\start-collector.cmd -RestoreClash
```

This restores the global script exactly as it was before the first run and restarts Clash Verge when needed. The original file is kept in `.setup-state\clash\`. To remove the CA later, delete the `mitmproxy` entry from the Windows trusted root certificates.

## Configuration

The Collector needs no configuration. The Server starts without a configuration file too, then fills in its own `config.toml` (`./config.toml` on Linux, `.\config.toml` on Windows):

1. On the first start it runs `tailscale status --json` and lists Windows devices in your tailnet.
2. It asks you to confirm the Collector: `[Y/n]` when one device is found, or a number when several are found. Nothing is selected automatically.
3. It saves `[device] host` and `port = 8766` and keeps every other setting in the file.
4. On later starts it reuses the saved address, skips discovery, and connects in the background.

If Tailscale is missing, not signed in, or lists no Windows device, the Server says so and lets you type the Collector's Tailscale IPv4 address or skip; it still starts either way. A device being listed as online does not mean the Collector is running: the page shows `采集端在线` only after the Server has connected and completed the protocol handshake. Without an interactive terminal, discovery is skipped and the Server starts with the saved address.

To use a different Collector, clear `[device] host` in `config.toml` and start the Server again.

Account details, venues and courts are never typed by hand. Open the Server page, click `自动获取 Token`, and the Server asks the signed-in account for its venues and courts and writes the complete `config.toml`. Existing `[device]`, `offset_days` and `[venues.*.auto]` values are kept. `同步配置` regenerates it; a failed sync keeps the previous file and shows the reason in the log and the page.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. The page shows `采集端在线` once the Server has dialed the Collector. `/api/health` returns `{"app":"badminton-server","status":"ok"}`.
