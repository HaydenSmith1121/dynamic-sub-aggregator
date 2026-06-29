#!/usr/bin/env bash
set -euo pipefail

RAW_BASE="${REPO_RAW_BASE:-https://raw.githubusercontent.com/HaydenSmith1121/dynamic-sub-aggregator/main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/sub-aggregator}"
CONFIG_DIR="${CONFIG_DIR:-/etc/sub-aggregator}"
CONFIG_FILE="${CONFIG_FILE:-${CONFIG_DIR}/config.json}"
SERVICE_FILE="/etc/systemd/system/sub-aggregator.service"
PORT="${SUB_AGG_PORT:-25888}"
HOST="${SUB_AGG_HOST:-0.0.0.0}"
TOKEN="${SUB_AGG_TOKEN:-$(openssl rand -hex 16)}"
PROFILE_NAME="${SUB_AGG_PROFILE_NAME:-my-subscription}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root." >&2
  exit 1
fi

echo "[1/6] Installing packages..."
apt-get update
apt-get install -y python3 python3-yaml curl ca-certificates openssl

echo "[2/6] Installing service files..."
install -d -m 755 "${INSTALL_DIR}" "${CONFIG_DIR}"
curl -fsSL "${RAW_BASE}/sub_aggregator.py" -o "${INSTALL_DIR}/sub_aggregator.py"
chmod 755 "${INSTALL_DIR}/sub_aggregator.py"

if [ ! -f "${CONFIG_FILE}" ]; then
  cat > "${CONFIG_FILE}" <<EOF
{
  "default_update_interval": 12,
  "profiles": {
    "${TOKEN}": {
      "name": "${PROFILE_NAME}",
      "group_name": "Proxy",
      "xui": {
        "db_path": "/etc/x-ui/x-ui.db",
        "client_emails": []
      },
      "manual_userinfo": {
        "total_gb": 1000,
        "expire": "2026-12-31"
      },
      "sources": [],
      "links": []
    }
  }
}
EOF
  chmod 600 "${CONFIG_FILE}"
else
  TOKEN="$(python3 - <<PY
import json
with open("${CONFIG_FILE}", "r", encoding="utf-8") as f:
    data = json.load(f)
profiles = data.get("profiles") or {}
print(next(iter(profiles.keys()), "${TOKEN}"))
PY
)"
fi

echo "[3/6] Creating systemd service..."
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=Dynamic 3X-UI Subscription Aggregator
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=SUB_AGG_CONFIG=${CONFIG_FILE}
Environment=SUB_AGG_HOST=${HOST}
Environment=SUB_AGG_PORT=${PORT}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/sub_aggregator.py
Restart=always
RestartSec=3
User=root

[Install]
WantedBy=multi-user.target
EOF

echo "[4/6] Starting service..."
systemctl daemon-reload
systemctl enable --now sub-aggregator
systemctl restart sub-aggregator

echo "[5/6] Checking service..."
sleep 1
if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null; then
  echo "Service health check OK."
else
  echo "Service health check failed. Run: journalctl -u sub-aggregator -n 80 --no-pager" >&2
  exit 1
fi

if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  echo "[6/6] Opening UFW port ${PORT}/tcp..."
  ufw allow "${PORT}/tcp"
else
  echo "[6/6] UFW is not active; skip local firewall rule."
fi

PUBLIC_IP="$(curl -fsS --max-time 5 https://api.ipify.org || true)"

cat <<EOF

Installed.

Config file:
  ${CONFIG_FILE}

Edit it:
  nano ${CONFIG_FILE}

Restart after editing:
  systemctl restart sub-aggregator

Local health check:
  curl http://127.0.0.1:${PORT}/health

Clash subscription:
  http://${PUBLIC_IP:-YOUR_SERVER_IP}:${PORT}/clash/${TOKEN}

Base64 subscription:
  http://${PUBLIC_IP:-YOUR_SERVER_IP}:${PORT}/base64/${TOKEN}

Nginx reverse proxy snippet if you want /agg/ under an existing domain:

location /agg/ {
    proxy_pass http://127.0.0.1:${PORT}/;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
}

EOF
