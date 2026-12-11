#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
mkdir -p ~/.config/systemd/user
unit="$HOME/.config/systemd/user/doubao-hub-standalone.service"
cat > "$unit" <<EOF
[Unit]
Description=Doubao Hub scheduler
After=network.target
[Service]
ExecStart=/bin/bash "$PWD/start.sh"
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable doubao-hub-standalone.service
systemctl --user restart doubao-hub-standalone.service
