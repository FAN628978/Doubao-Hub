#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
if [[ -f hub.env ]]; then
    set -a
    source ./hub.env
    set +a
fi
if [[ $# -gt 0 ]]; then
    exec python3 manage.py "$@"
fi
export PATH="$HOME/.local/bin:$PATH"
listen_host="${HUB_HOST:-127.0.0.1}"
# asyncio binds both IP families when passed an empty host.
if [[ "$listen_host" == '*' ]]; then
    listen_host=''
fi
extras=()
if [[ "${HUB_VIDEO_STORAGE:-local}" == s3 ]]; then
    extras+=(--extra s3)
fi
exec uv run --frozen --no-dev "${extras[@]}" python -m uvicorn hub:app --host "$listen_host" --port "${HUB_PORT:-8771}" --no-proxy-headers --no-access-log
