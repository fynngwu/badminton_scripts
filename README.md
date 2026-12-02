# Badminton Scripts

## Quick Start (Windows)

### Requirements

- Windows 10 or 11
- Git
- Clash Verge Rev, installed and configured
- Internet access

Python, uv, Node.js and npm do not need to be
installed manually.

### Install and Run

```powershell
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
.\start.cmd
```

On the first startup, approve the mitmproxy certificate
only if you trust the local proxy.

Open http://127.0.0.1:8000/ in your browser.

The launcher automatically:

- Installs uv and Python 3.11.
- Detects and repairs broken Python installations.
- Creates or repairs virtual environments.
- Installs project dependencies.
- Starts the Server and Collector.
- Initializes configuration when credentials are available.

Keep both terminal windows open.
Press Ctrl+C in each window to stop the applications.

## Remote Deployment (Ubuntu + Windows)

### Windows Collector

Install Git, Clash Verge Rev and Tailscale.

```powershell
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
.\start-collector.cmd
```

### Ubuntu Server

Install system dependencies:

```bash
sudo apt update
sudo apt install -y git curl nodejs npm
```

Install Tailscale and connect both machines
to the same tailnet.

```bash
git clone -b main https://github.com/fynngwu/badminton_scripts.git
cd badminton_scripts
bash start.sh
```

Select the Collector device when prompted.

Open http://127.0.0.1:8000/ in your browser.

Restrict TCP port 8766 to the Server device using
Windows Firewall and Tailscale access controls.
Do not expose it to untrusted networks.

## Configuration

The Server automatically creates `config.toml`.

For local Windows deployment:

```toml
[device]
host = "127.0.0.1"
port = 8766
```

For remote deployment, use the Collector's Tailscale IP.

Clear the device host and restart the Server to
select another Collector.

## Update

Stop the running applications before updating.

```bash
git switch main
git pull --ff-only origin main
```

Restart using the same launcher.

Local configuration and logs are ignored by Git.

## Troubleshooting

- Collector offline: check the Collector window,
  device address and network connection.
- Python errors: close both applications and
  restart the launcher to repair the environment.
- Credential initialization failed: retry using
  the controls in the web interface.
- Port conflicts: check the startup output.
  The Collector automatically releases ports
  8080, 8765 and 8766.

Server logs are stored in `logs/`.

Health check: http://127.0.0.1:8000/api/health

## Restore Clash Configuration

```powershell
.\start-collector.cmd -RestoreClash
```

This restores the original Clash extension script.
The installed proxy CA can be removed separately
from the Windows trusted root certificate store.
