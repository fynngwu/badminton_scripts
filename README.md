# Badminton Scripts

## Requirements

- Ubuntu with Bash and curl, or Windows with PowerShell. The launchers manage Python and dependencies with uv.
- Internet access on first startup or when dependencies change.
- Server and Collector on Tailscale. Restrict the Server port (8000) and the Collector channel (8766) to trusted devices in your tailnet policy.

## Server (Linux)

```bash
./start.sh
```

## Server (Windows)

```powershell
.\start.cmd
```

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
7. Runs the Collector in the foreground. The Collector starts and stops mitmdump itself and uses the fixed ports above; it listens for the Server only on this machine's Tailscale IPv4 address and stops with a clear message when `tailscale ip -4` returns none. Press `Ctrl+C` to stop it.

The first run needs administrator rights for step 5 only. Approving continues in a new elevated window, where the Collector also runs.

To undo the Clash change, run:

```powershell
.\start-collector.cmd -RestoreClash
```

This restores the global script exactly as it was before the first run and restarts Clash Verge when needed. The original file is kept in `.setup-state\clash\`. To remove the CA later, delete the `mitmproxy` entry from the Windows trusted root certificates.

## Configuration

The Server starts without a configuration file. Launch it once, set `[device] host` to the Collector's tailnet address in `.\config.toml` or `./config.toml`, then restart.

Account details, venues and courts are never typed by hand. Open the Server page, click `自动获取 Token`, and the Server asks the signed-in account for its venues and courts and writes the complete `config.toml`. Existing `[device]`, `offset_days` and `[venues.*.auto]` values are kept. `同步配置` regenerates it; a failed sync keeps the previous file and shows the reason in the log and the page.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. The page shows `采集端在线` once the Server has dialed the Collector. `/api/health` returns `{"app":"badminton-server","status":"ok"}`.
