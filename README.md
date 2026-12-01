# Badminton Scripts

## Requirements

- Ubuntu with Bash and curl, or Windows with PowerShell. The Server launcher manages Python and dependencies with uv.
- Internet access on first startup or when dependencies change.
- Optional: connect the Server to Tailscale and put its CLI on `PATH` for read-only remote access. Restrict TCP 8000 to trusted devices in your tailnet policy; do not expose it to the public internet.

## Server (Linux)

```bash
./start.sh
```

## Server (Windows)

```powershell
.\start.cmd
```

## Collector (Windows)

Not included in the one-command startup release.

## Configuration

On first startup, the launcher creates `config.toml` beside itself if it is missing. Fill in the `YOUR_*` fields for your account and venues, remove unused venue blocks, and run the launcher again. Existing configuration is preserved. Server logs are in `logs/debug.log`.

## Connectivity Check

Start the Server, then open `http://127.0.0.1:8000/` on the same machine. From a trusted tailnet device, open `http://TAILSCALE_IP:8000/` for read-only access. `/api/health` returns `{"app":"badminton-server","status":"ok"}` on either address.
