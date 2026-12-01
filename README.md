# Badminton Scripts

Two independent programs: a booking server and a Windows credential collector. The collector uploads credentials to the server over a private network; the server exposes a web UI on its own port.

## Requirements

- Python 3.11 on every machine (`python3.11`, `py -3.11`).
- A Python package index reachable from each machine, or a local wheel directory.
- Ubuntu: `sudo apt install -y python3.11-venv unzip curl`.
- Windows: Python 3.11 x64 with the launcher, or the embeddable distribution.
- Collector only: Google Chrome or Edge, a proxy client that forwards the login host to `127.0.0.1:8080`, and the mitmproxy CA certificate trusted at machine level.
- Server and collector reach each other over a private encrypted network. Both listen on loopback by default.

## Server (Linux)

```bash
# Unzip the deployment package and install its dependencies
cd ~/badminton-server
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install --find-links wheels badminton-server==0.1.0

# Create the data directory and the configuration file
mkdir -p data
cp -n config.example.toml data/config.toml
$EDITOR data/config.toml

# Start the server (data directory holds config.toml and logs/)
.venv/bin/python -m server.app --data-dir data --host 127.0.0.1 --port 8000
```

## Server (Windows)

```powershell
# Unzip the deployment package and install its dependencies
cd C:\badminton-server
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install --find-links wheels badminton-server==0.1.0

# Create the data directory and the configuration file
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\config.toml)) { Copy-Item config.example.toml data\config.toml }
notepad data\config.toml

# Start the server
.\.venv\Scripts\python.exe -m server.app --data-dir data --host 127.0.0.1 --port 8000
```

## Collector (Windows)

```powershell
# Unzip the deployment package and install its dependencies
cd C:\badminton-collector
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install --find-links wheels badminton-collector==0.1.0

# Create the configuration file and set [device] server to the server address
New-Item -ItemType Directory -Force data | Out-Null
if (!(Test-Path data\collector.toml)) { Copy-Item collector.example.toml data\collector.toml }
notepad data\collector.toml

# Generate the mitmproxy CA (first run only), then trust it at machine level
.\.venv\Scripts\mitmdump.exe --listen-host 127.0.0.1 --listen-port 8080
# Ctrl+C after .mitmproxy\mitmproxy-ca-cert.cer appears, then in an elevated shell:
certutil -addstore -f Root "$env:USERPROFILE\.mitmproxy\mitmproxy-ca-cert.cer"

# Start the collector
.\.venv\Scripts\python.exe -m collector.app --data-dir data
```

Start order: server, then collector, then click **Fetch token** in the web UI.

## Configuration

`data/config.toml` (server; the venue keys `badminton` and `tennis` are fixed):

```toml
[user]
id = "YOUR_USER_ID"
customer_id = "YOUR_CUSTOMER_ID"
name = "YOUR_NAME"
tel = "YOUR_PHONE"

[order]
token = ""

[venues.badminton]
id = "YOUR_VENUE_ID"
name = "YOUR_VENUE_NAME"
offset_days = 1

[venues.badminton.auto]
slot_start = "HH:MM"
slot_end = "HH:MM"
save_order_at = "HH:MM:SS"
court_no = "COURT_NUMBER"
daily_restart = false

[venues.badminton.courts]
COURT_NUMBER = "YOUR_COURT_ID"

[venues.tennis]
id = "YOUR_OTHER_VENUE_ID"
name = "YOUR_OTHER_VENUE_NAME"
offset_days = 1

[venues.tennis.auto]
slot_start = "HH:MM"
slot_end = "HH:MM"
save_order_at = "HH:MM:SS"
court_no = "COURT_NUMBER"
daily_restart = false

[venues.tennis.courts]
COURT_NUMBER = "YOUR_OTHER_COURT_ID"
```

`data/collector.toml` (collector):

```toml
[mitm]
host = "127.0.0.1"
port = 8080
inbox_port = 8765

[device]
server = "SERVER_HOST:8000"
name = "YOUR_DEVICE_NAME"
```

- `[order].token` stays empty; the server holds it in memory only.
- `--data-dir` wins over the `SERVER_DATA_DIR` / `COLLECTOR_DATA_DIR` environment variables; without either, the current directory is used.
- The server reloads the configuration within about one second of saving.

## Connectivity Check

On the server machine, confirm the API is answering:

```bash
curl -fsS http://127.0.0.1:8000/api/state | head -c 200
```

On the machine that hosts the collector, confirm it reaches the server over the private network:

```powershell
Invoke-RestMethod http://SERVER_HOST:8000/api/state | Select-Object -ExpandProperty device
```

Expected: `connected` becomes `True` once the collector starts, then `token_set` becomes `True` after **Fetch token**. Check both logs when either stays `False`:

```bash
tail -f data/logs/debug.log          # server
```

```powershell
Get-Content .\data\collector.log -Tail 50 -Wait   # collector
```
