#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if command -v uv >/dev/null 2>&1; then
    uv_exe=uv
else
    uv_exe="$PWD/.uv/uv"
    if [[ ! -x "$uv_exe" ]]; then
        uv_mirror=https://mirrors.ustc.edu.cn/github-release/astral-sh/uv/LatestRelease/
        curl -fsSL --max-time 20 "${uv_mirror}uv-installer.sh" |
            UV_DOWNLOAD_URL="$uv_mirror" UV_UNMANAGED_INSTALL="$PWD/.uv" sh ||
            curl -fsSL --max-time 20 https://astral.sh/uv/install.sh |
                env -u UV_DOWNLOAD_URL UV_UNMANAGED_INSTALL="$PWD/.uv" sh
    fi
fi

echo "[server] Building frontend..."
(
    cd web
    npm install
    npm run build
)

if ! env -u VIRTUAL_ENV -u CONDA_PREFIX "$uv_exe" python find --project apps/server --no-python-downloads 3.11; then
    "$uv_exe" python install 3.11 --mirror https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/ ||
        "$uv_exe" python install 3.11 --mirror https://github.com/astral-sh/python-build-standalone/releases/download
fi
"$uv_exe" sync --inexact --project apps/server --python 3.11 --no-python-downloads \
    --default-index https://pypi.tuna.tsinghua.edu.cn/simple ||
    "$uv_exe" sync --inexact --project apps/server --python 3.11 --no-python-downloads \
        --default-index https://pypi.org/simple
exec "$uv_exe" run --no-sync --project apps/server --python 3.11 -- python -m server.app --open-browser \
    --data-dir . --config-template apps/server/config.example.toml "$@"
