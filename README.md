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

Double-click `start-collector.cmd` in the project root, or run it from a terminal:

```powershell
.\start-collector.cmd
```

It works on a fresh Windows 10/11 install and checks the real state of every step, so rerunning it skips whatever is already set up:

1. Installs uv, Python 3.11 and the workspace dependencies with uv.
2. Creates `.collector\collector.toml` from `apps\collector\collector.example.toml` when it is missing; an existing file is kept.
3. Installs Clash Verge Rev with winget when it is absent, then starts it once and waits for its profile directory to initialize. A new machine usually needs a subscription first: import it in Clash Verge, then choose `已配置，继续` when the script asks.
4. Generates the mitmproxy CA when missing. Before trusting it the script explains what it does and asks for confirmation; the administrator prompt that follows is only for adding the CA to `LocalMachine\Root`. Decline and nothing is changed.
5. Adds the reservation domain to the Clash Verge global script `profiles\Script.js`. An existing script is wrapped, never replaced, and its original content is backed up.
6. Runs the Collector in the foreground. The Collector starts and stops mitmdump itself; press `Ctrl+C` to stop it.

The first run needs administrator rights for step 4 only. Approving continues in a new elevated window, where the Collector also runs.

Options:

| Option | Effect |
| --- | --- |
| `-Check` | Print the current state and exit without installing, changing or starting anything. |
| `-InstallCert` | Confirm the CA trust again after it was declined earlier. |
| `-Resync` | Force `uv sync` even when dependencies look up to date. |
| `-RestoreClash` | Restore the Clash global script exactly as it was before the first run and exit. |

To undo the Clash change, run `.\start-collector.cmd -RestoreClash` and restart Clash Verge if it does not restart on its own. The original script stays in `.setup-state\clash\`. To remove the CA later, delete the `mitmproxy` entry whose thumbprint matches `.setup-state\ca_thumbprint.txt` from the Windows trusted root certificates.

## Configuration

The Server starts without a configuration file. Launch it once, set `[device] host` to the Collector's tailnet address in `.\config.toml` or `./config.toml`, then restart.

Account details, venues and courts are never typed by hand. Open the Server page, click `自动获取 Token`, and the Server asks the signed-in account for its venues and courts and writes the complete `config.toml`. Existing `[device]`, `offset_days` and `[venues.*.auto]` values are kept. `同步配置` regenerates it; a failed sync keeps the previous file and shows the reason in the log and the page.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. The page shows `采集端在线` once the Server has dialed the Collector. `/api/health` returns `{"app":"badminton-server","status":"ok"}`.
