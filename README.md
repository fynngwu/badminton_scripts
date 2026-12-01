# Badminton Scripts

## Requirements

- Python 3.11 with `venv` and `pip`, and access to a Python package index. No source checkout or Node.js is needed.
- Server: Ubuntu, Windows, or macOS. On macOS, use the Linux commands with `python3.11` from your Python installation.
- Collector: 64-bit Windows, a signed-in desktop session, and the Windows client open on the booking page.
- For separate machines, join the same Tailscale network and allow only trusted clients to reach the Server on TCP 8000. The app has no separate network authentication; do not expose it to the public internet.

## Server (Linux)

From the extracted `server.zip` directory:

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install --find-links wheels 'badminton-server==0.1.0'
mkdir -p data
[ -f data/config.toml ] || cp config.example.toml data/config.toml
```

Edit `data/config.toml` as described below, or generate it (see Configuration), then run:

```sh
.venv/bin/python -m server.app --data-dir data
# For cross-machine access, use this instead:
.venv/bin/python -m server.app --data-dir data --host "$(tailscale ip -4)" --port 8000
```

## Server (Windows)

From the extracted `server.zip` directory in PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --find-links wheels 'badminton-server==0.1.0'
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\config.toml)) { Copy-Item config.example.toml data\config.toml }
```

Edit `data\config.toml` as described below, then run:

```powershell
.\.venv\Scripts\python.exe -m server.app --data-dir data
# For cross-machine access, use this instead:
.\.venv\Scripts\python.exe -m server.app --data-dir data --host (tailscale ip -4) --port 8000
```

## Collector (Windows)

From the extracted `collector.zip` directory in PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --find-links wheels 'badminton-collector==0.1.0'
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\collector.toml)) { Copy-Item collector.example.toml data\collector.toml }
```

Edit `data\collector.toml` as described below, then run:

```powershell
.\.venv\Scripts\python.exe -m collector.app --data-dir data
```

## Configuration

- Server: generate `config.toml` from the service instead of filling placeholders. Start the Server and the Collector, request one token in the UI, keep the Server running on its default `127.0.0.1:8000`, then run:

```sh
.venv/bin/python -m server.setup --data-dir data           # discovers account, venues and courts
.venv/bin/python -m server.setup --data-dir data --dry-run # print only, write nothing
```

The generator keeps your existing `[order].token` and `[venues.*.auto]` values, maps the first open badminton and tennis venue it finds to the `badminton` and `tennis` keys, and backs up the previous file as `config.toml.bak-<timestamp>`. Edit the generated file if the mapping is not what you want. To fill it in by hand, replace the placeholders instead; leave `[order].token` empty. The default bind is `127.0.0.1:8000`; use the Tailscale bind command above for a remote Collector.
- Collector: set `[device].server` to `SERVER_HOST:8000`, replacing `SERVER_HOST` with the Server's `tailscale ip -4` address or MagicDNS name. Do not add a URL path. `[device].name` is a display label, not a password. Keep the local proxy and inbox ports free.
- Collector proxy: use rule mode and send only your booking site to the local HTTP proxy at `127.0.0.1:8080` (or the configured port). On first start, mitmproxy creates a CA. From PowerShell as the same Windows user, run `certutil -user -addstore Root "$env:USERPROFILE\.mitmproxy\mitmproxy-ca-cert.cer"`, then fully exit and restart the desktop client. Keep the desktop unlocked. Do not share the CA private key.
- Data: `--data-dir` selects the configuration and log directory. Preserve it when upgrading. Server logs to `logs/debug.log`; Collector logs to `collector.log`.

## Connectivity Check

From PowerShell on the Collector machine, set `$ServerHost` to the Server's Tailscale IP or MagicDNS name:

```powershell
$ServerHost = 'SERVER_HOST'
tailscale ping $ServerHost
Test-NetConnection $ServerHost -Port 8000
(Invoke-RestMethod "http://${ServerHost}:8000/api/state").device
```

For a local Server, open `http://127.0.0.1:8000/`; for a remote Server, open `http://SERVER_HOST:8000/`. The state should show `offline` before the Collector starts and `online` once it connects. Request a credential refresh in the UI: it should show `refreshing`, then `online` with the last result. Stop the Collector or interrupt its connection to verify `offline`; restore the connection and verify that it returns to `online`.
