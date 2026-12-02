#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-server"

if command -v uv >/dev/null 2>&1; then
    uv_exe=uv
else
    uv_exe="$PWD/.uv/uv"
    if [[ ! -x "$uv_exe" ]]; then
        curl --fail --show-error --silent --location https://astral.sh/uv/install.sh |
            UV_UNMANAGED_INSTALL="$PWD/.uv" sh
    fi
fi

echo "[server] Building frontend..."
(
    cd web
    npm install
    npm run build
)

exec "$uv_exe" run --package badminton-server -- python -m server.app \
    --data-dir . --config-template apps/server/config.example.toml "$@"
