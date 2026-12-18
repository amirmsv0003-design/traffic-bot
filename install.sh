#!/usr/bin/env bash
# Traffic Bot installer (Ubuntu/Debian, systemd, run as root)
#   Install / update:  bash <(curl -fsSL https://raw.githubusercontent.com/amirmsv0003-design/traffic-bot/main/install.sh)
#   Uninstall:         bash <(curl -fsSL https://raw.githubusercontent.com/amirmsv0003-design/traffic-bot/main/install.sh) uninstall
# Non-interactive: BOT_TOKEN=... CHAT_ID=... [DOMAIN=...] [IFACE=...] bash install.sh
set -euo pipefail

REPO="amirmsv0003-design/traffic-bot"
RAW="https://raw.githubusercontent.com/${REPO}/main"
APP_DIR=/opt/trafficbot
DATA_DIR=/var/lib/trafficbot
UNIT=/etc/systemd/system/trafficbot.service
CADDYFILE=/etc/caddy/Caddyfile
WEB_PORT=8080
HTTPS_PORT=8443

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root (use sudo)."
command -v systemctl >/dev/null || die "systemd is required."

# ---------- uninstall ----------
if [ "${1:-}" = "uninstall" ]; then
  systemctl disable --now trafficbot 2>/dev/null || true
  rm -f "$UNIT"
  systemctl daemon-reload
  rm -rf "$APP_DIR"
  say "Service and program files removed."
  say "Your usage data is kept in $DATA_DIR (delete it manually if you want)."
  say "Caddy and its config were not touched."
  exit 0
fi

# ---------- helpers ----------
# ask VAR "prompt": skipped if VAR is already set in the environment
ask() {
  local var=$1 prompt=$2 ans=""
  if [ -n "${!var:-}" ]; then return 0; fi
  if [ -r /dev/tty ]; then
    read -r -p "$prompt: " ans < /dev/tty || true
  fi
  printf -v "$var" '%s' "$ans"
}

# old KEY: read a value from the existing service file (if any)
old() {
  [ -f "$UNIT" ] && sed -n "s/^Environment=\"$1=\(.*\)\"\$/\1/p" "$UNIT" | head -n1 || true
}

BOT_TOKEN=${BOT_TOKEN:-}
CHAT_ID=${CHAT_ID:-}
DOMAIN=${DOMAIN:-}
IFACE=${IFACE:-}

OLD_TOKEN=$(old BOT_TOKEN)
OLD_CHAT=$(old CHAT_ID)
OLD_IFACE=$(old IFACE)
OLD_URL=$(old WEBAPP_URL)
OLD_HOST=${OLD_URL#https://}
OLD_HOST=${OLD_HOST%%:*}

# ---------- questions ----------
echo
say "Traffic Bot installer"
echo "    Get a bot token from @BotFather and your numeric ID from @userinfobot."
echo

ask BOT_TOKEN "Bot token${OLD_TOKEN:+ (Enter = keep current)}"
BOT_TOKEN=${BOT_TOKEN:-$OLD_TOKEN}
[[ $BOT_TOKEN =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || die "Invalid bot token (should look like 123456789:AAxxxx)."

ask CHAT_ID "Your Telegram numeric ID${OLD_CHAT:+ (Enter = keep $OLD_CHAT)}"
CHAT_ID=${CHAT_ID:-$OLD_CHAT}
[[ $CHAT_ID =~ ^[0-9]+$ ]] || die "Invalid ID (digits only, get it from @userinfobot)."

echo
echo "    The Mini App dashboard needs a domain pointing to this server (free: duckdns.org)."
ask DOMAIN "Domain for the Mini App${OLD_HOST:+ (Enter = keep $OLD_HOST)} (Enter = skip, type 'none' to disable)"
if [ -z "$DOMAIN" ]; then DOMAIN=$OLD_HOST; fi
if [ "$DOMAIN" = "none" ]; then DOMAIN=""; fi
if [ -n "$DOMAIN" ]; then
  [[ $DOMAIN =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]] || die "Invalid domain: $DOMAIN"
fi
IFACE=${IFACE:-$OLD_IFACE}
[[ -z $IFACE || $IFACE =~ ^[A-Za-z0-9._-]+$ ]] || die "Invalid interface name."

# ---------- packages ----------
export DEBIAN_FRONTEND=noninteractive
need=""
command -v python3 >/dev/null || need="python3"
command -v curl >/dev/null || need="$need curl"
if [ -n "$need" ]; then
  say "Installing: $need"
  apt-get update -qq
  # shellcheck disable=SC2086
  apt-get install -y -qq $need
fi

# ---------- program files ----------
say "Installing bot to $APP_DIR"
mkdir -p "$APP_DIR" "$DATA_DIR"
chmod 700 "$DATA_DIR"
SRC_DIR=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)
if [ -n "$SRC_DIR" ] && [ -f "$SRC_DIR/trafficbot.py" ]; then
  install -m 755 "$SRC_DIR/trafficbot.py" "$APP_DIR/trafficbot.py"
else
  curl -fsSL "$RAW/trafficbot.py" -o "$APP_DIR/trafficbot.py.new" || die "Download failed."
  python3 -m py_compile "$APP_DIR/trafficbot.py.new" || die "Downloaded file is broken."
  chmod 755 "$APP_DIR/trafficbot.py.new"
  mv "$APP_DIR/trafficbot.py.new" "$APP_DIR/trafficbot.py"
fi
rm -rf "$APP_DIR/__pycache__"

# ---------- Caddy (HTTPS for the Mini App) ----------
WEBAPP_URL=""
if [ -n "$DOMAIN" ]; then
  WEBAPP_URL="https://$DOMAIN:$HTTPS_PORT"

  PUB_IP=$(curl -4 -fsS --max-time 8 https://api.ipify.org 2>/dev/null || true)
  DNS_IP=$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)
  if [ -n "$PUB_IP" ] && [ "$PUB_IP" != "$DNS_IP" ]; then
    warn "$DOMAIN resolves to '${DNS_IP:-nothing}' but this server is $PUB_IP."
    warn "The HTTPS certificate will fail until the domain points here."
  fi

  if ! command -v caddy >/dev/null; then
    say "Installing Caddy"
    apt-get update -qq
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq
    apt-get install -y -qq caddy
  fi

  say "Configuring Caddy for $DOMAIN:$HTTPS_PORT"
  mkdir -p /etc/caddy
  [ -f "$CADDYFILE" ] && cp "$CADDYFILE" "$CADDYFILE.bak.$(date +%s)"
  if [ -f "$CADDYFILE" ]; then
    sed -i '/# trafficbot-begin/,/# trafficbot-end/d' "$CADDYFILE"
    # replace the stock package Caddyfile, keep anything custom
    if grep -q '/usr/share/caddy' "$CADDYFILE"; then : > "$CADDYFILE"; fi
  fi
  cat >> "$CADDYFILE" <<EOF
# trafficbot-begin
$DOMAIN:$HTTPS_PORT {
	reverse_proxy 127.0.0.1:$WEB_PORT
}
# trafficbot-end
EOF
  caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1 || die "Caddyfile is invalid; backup is next to it."
  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl restart caddy

  if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    say "Opening ports 80 and $HTTPS_PORT in ufw"
    ufw allow 80/tcp >/dev/null
    ufw allow "$HTTPS_PORT"/tcp >/dev/null
  fi
fi

# ---------- systemd service ----------
say "Writing service"
umask 077
{
  echo "[Unit]"
  echo "Description=Traffic Telegram Bot"
  echo "After=network-online.target"
  echo "Wants=network-online.target"
  echo
  echo "[Service]"
  echo "Environment=\"BOT_TOKEN=$BOT_TOKEN\""
  echo "Environment=\"CHAT_ID=$CHAT_ID\""
  [ -n "$IFACE" ] && echo "Environment=\"IFACE=$IFACE\""
  [ -n "$WEBAPP_URL" ] && echo "Environment=\"WEBAPP_URL=$WEBAPP_URL\""
  echo "Environment=\"WEB_PORT=$WEB_PORT\""
  echo "ExecStart=/usr/bin/python3 $APP_DIR/trafficbot.py"
  echo "Restart=always"
  echo "RestartSec=5"
  echo "NoNewPrivileges=true"
  echo "PrivateTmp=true"
  echo "ProtectSystem=full"
  echo "ProtectHome=true"
  echo
  echo "[Install]"
  echo "WantedBy=multi-user.target"
} > "$UNIT"
chmod 600 "$UNIT"

systemctl daemon-reload
systemctl enable trafficbot >/dev/null 2>&1
systemctl restart trafficbot
sleep 3
if ! systemctl is-active --quiet trafficbot; then
  journalctl -u trafficbot -n 20 --no-pager || true
  die "Service failed to start (see log above)."
fi

# ---------- test message ----------
if curl -fsS --max-time 15 -X POST "https://api.telegram.org/bot$BOT_TOKEN/sendMessage" \
     --data-urlencode "chat_id=$CHAT_ID" \
     --data-urlencode "text=✅ Traffic bot installed. Send /usage to see your traffic, then /calibrate <GB> to match your provider's number." \
     >/dev/null 2>&1; then
  say "Test message sent to Telegram."
else
  warn "Could not send a Telegram message. Check the token, and press Start on your bot first."
fi

echo
say "Done!"
echo "    Logs:    journalctl -u trafficbot -f"
echo "    Next:    in Telegram send /calibrate <GB used according to your provider>"
if [ -n "$WEBAPP_URL" ]; then
  echo "    App:     $WEBAPP_URL  (open it from the bot's Dashboard button)"
  echo "    If the dashboard does not open: journalctl -u caddy -n 30 (ports 80 and $HTTPS_PORT must be open)"
fi
