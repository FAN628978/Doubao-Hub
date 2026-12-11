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
exec uv run --frozen --no-dev python -m uvicorn hub:app --host "${HUB_HOST:-127.0.0.1}" --port "${HUB_PORT:-8771}" --no-proxy-headers --no-access-log
