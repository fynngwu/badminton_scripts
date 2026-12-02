# Badminton Scripts

## Requirements

- Ubuntu with Bash and curl, or Windows with PowerShell. The launchers manage Python and dependencies with uv.
- Internet access on first startup or when dependencies change.
- Tailscale when the Server and the Collector run on different machines: installed and signed in on both, in the same tailnet. The Server machine needs the `tailscale` command on `PATH`, which it uses to find the Collector. Not needed when both run on the same Windows machine, where the Server connects to `127.0.0.1`.
- Clash Verge Rev installed and configured on the Collector machine.
- Access control, required because port 8766 carries credentials and window control:
  - Windows firewall on the Collector machine: allow inbound TCP 8766 only from the Server, never from the LAN or other untrusted addresses.
  - Tailscale ACL: allow only the Server device to reach the Collector device on TCP 8766.

## Server (Linux)

```bash
./start.sh
```

If `config.toml` does not point at a Collector yet, the first start finds Windows devices on Tailscale and asks you to confirm one, then saves its address. Later starts reuse the saved address and reconnect automatically. See [Configuration](#configuration).

## Server (Windows)

Double-click `start.cmd` in the project root, or run it from a terminal:

```powershell
.\start.cmd
```

It installs uv into `%USERPROFILE%\.local\bin` with the official installer when needed, adds that directory to the user PATH and the current process PATH, runs `uv python install 3.11`, and syncs the Server dependencies with `uv sync --package badminton-server`. It then runs the Server in the foreground; press `Ctrl+C` to stop it.

The page is served from the `web_dist` committed in this repository, so Windows needs no Node.js. The Server and the Collector share one uv and one `.venv`; each launcher syncs the whole workspace, so starting either one keeps the dependencies of the other.

The Server and the Collector start independently: the launcher does not start the Collector. On Windows it selects the Collector exactly like the Linux launcher, but offers the local `127.0.0.1` first, so a Collector on the same machine is reached over `ws://127.0.0.1:8766/device` without Tailscale. Start `start-collector.cmd` in a second window, in either order.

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
4. Frees the Collector ports (8080, 8765, 8766), which are reserved for the Collector. Every process listening on one of them is force-stopped, printed with its PID and ports; if a port is still in use afterwards, the launcher stops.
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

The Collector needs no configuration file and no addresses: it listens on fixed ports (mitmproxy `127.0.0.1:8080`, credential inbox `127.0.0.1:8765`, device channel `0.0.0.0:8766`) and the Server connects to it over Tailscale.

The Server creates its own `config.toml` (`./config.toml` on Linux, `.\config.toml` on Windows) and fills in the Collector before the web server starts:

1. If `[device] host` already has a value, it is used as is and no device is discovered.
2. Otherwise the Server collects candidates: on Windows the local `127.0.0.1` (`Local Collector (this machine)`), then the online Windows devices that have a Tailscale IPv4 address from `tailscale status --json`:

   ```text
   Available Collector devices:
     1. Local Collector (this machine) (127.0.0.1)
     2. windows-desktop                 (100.x.x.x)
     3. windows-laptop                  (100.x.x.x)

   Select Collector [1-3, 0 to skip]:
   ```

   When only the local Collector is found, it is used without asking.
3. It writes the chosen address to `[device] host` with `port = 8766` and keeps every other setting in the file.
4. On every later start it goes straight to step 1 and connects in the background, re-dialing if the connection drops.

If Tailscale is missing, not signed in, or lists no online Windows device, the Server prints the reason and starts with the Collector offline; on Windows the local Collector stays a candidate. Without an interactive terminal it skips discovery and starts with the saved address. An online Windows device is only a candidate: the page shows `采集端在线` only after the Server has connected and completed the protocol handshake.

To use a different Collector, clear `[device] host` in `config.toml` and start the Server again.

Account details, venues and courts are never typed by hand. After the Server completes the WebSocket handshake with the Collector, it initializes itself in the background, with no browser open and no button to click:

1. If `config.toml` already has complete business configuration, nothing happens.
2. If the Collector has already reported complete credentials, the Server queries the account's venues and courts and writes the complete `config.toml` without fetching a new Token.
3. Otherwise the Server logs `尚无业务配置，自动获取 Token` and asks the Collector to refresh the Token once; the credentials it reports are then used as in step 2.

Only one initialization runs at a time. If the Collector is offline at startup, the Server keeps re-dialing in the background and initializes on the first successful connection. A failed fetch is logged with its reason (for example `采集端未连接` or `获取 Token 超时`) and there is no automatic retry after it; click `自动获取 Token` on the page to try again, and `同步配置` to regenerate the business configuration from the current credentials. Existing `[device]`, `offset_days` and `[venues.*.auto]` values are kept; a failed sync keeps the previous file and shows the reason in the log and the page.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. The page shows `采集端在线` once the Server has dialed the Collector. `/api/health` returns `{"app":"badminton-server","status":"ok"}`.
