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

```powershell
start-collector.cmd
```

First run installs dependencies, creates `.collector\collector.toml`, generates the mitmproxy CA and adds the reservation domain to the Clash Verge global script. The first launch asks for administrator rights once to trust the CA; rerun the script after it.

Options: `-Check` (report state only), `-InstallCert`, `-ConfigureClash`, `-RestartClash`, `-Resync`.

## Configuration

The Server starts without a configuration file. Launch it once, set `[device] host` to the Collector's tailnet address and `[device] data_dir` to the Collector's data directory on that machine in `.\config.toml` or `./config.toml`, then restart.

Account details, venues and courts are never typed by hand. Open the Server page, click `自动获取 Token`, and the Server asks the signed-in account for its venues and courts and writes the complete `config.toml`. Existing `[device]`, `offset_days` and `[venues.*.auto]` values are kept. `同步配置` regenerates it; a failed sync keeps the previous file and shows the reason in the log and the page.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. The page shows `采集端在线` once the Server has dialed the Collector. `/api/health` returns `{"app":"badminton-server","status":"ok"}`.
