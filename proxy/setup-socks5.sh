#!/usr/bin/env bash
# LeadForge SOCKS5 proxy setup for a fresh Ubuntu 22.04/24.04 or Debian 12 VPS.
#
# What it does:
#   * installs Dante (danted), listening on TCP 1080
#   * requires a username + password (random 32-char password, generated here)
#   * forwards ONLY to TCP port 25, so the proxy cannot be abused for web traffic
#   * opens 22 and 1080 in ufw
#   * writes the SOCKS5_PROXY value to /root/socks5_proxy.txt (mode 600). Never printed.
#
# Usage (as root):  bash setup-socks5.sh            # idempotent; keeps an existing password
#                   ROTATE=1 bash setup-socks5.sh   # new password
set -euo pipefail

PORT="${PORT:-1080}"
PUSER="${PUSER:-lfproxy}"
OUT=/root/socks5_proxy.txt

[ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq dante-server ufw openssl >/dev/null

IFACE="$(ip -o -4 route show to default | awk '{print $5; exit}')"
PUBIP="$(ip -o -4 addr show dev "$IFACE" | awk '{print $4}' | cut -d/ -f1 | head -n1)"
[ -n "$IFACE" ] && [ -n "$PUBIP" ] || { echo "Could not detect the network interface." >&2; exit 1; }

# Proxy user: no shell, no home, password-only use by danted.
id "$PUSER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$PUSER"
if [ ! -s "$OUT" ] || [ "${ROTATE:-0}" = 1 ]; then
  PASS="$(openssl rand -hex 16)"
  echo "$PUSER:$PASS" | chpasswd
  umask 077
  printf '%s:%s@%s:%s\n' "$PUSER" "$PASS" "$PUBIP" "$PORT" > "$OUT"
  unset PASS
fi
chmod 600 "$OUT"

cat > /etc/danted.conf <<EOF
logoutput: syslog
internal: 0.0.0.0 port = $PORT
external: $IFACE
socksmethod: username
clientmethod: none
user.privileged: root
user.unprivileged: nobody

client pass {
  from: 0.0.0.0/0 to: 0.0.0.0/0
  log: error
}

# Only SMTP (TCP 25), only CONNECT, only with a valid username/password.
socks pass {
  from: 0.0.0.0/0 to: 0.0.0.0/0 port = 25
  command: connect
  protocol: tcp
  socksmethod: username
  log: error
}

socks block {
  from: 0.0.0.0/0 to: 0.0.0.0/0
  log: connect error
}
EOF

ufw allow 22/tcp >/dev/null
ufw allow "$PORT"/tcp >/dev/null
ufw --force enable >/dev/null

systemctl enable danted >/dev/null 2>&1
systemctl restart danted
sleep 1
systemctl is-active --quiet danted || { journalctl -u danted -n 30 --no-pager >&2; exit 1; }

# Self-check: direct port 25 from this server (provider block shows up here).
if timeout 10 bash -c "exec 3<>/dev/tcp/gmail-smtp-in.l.google.com/25 && head -c 3 <&3" 2>/dev/null | grep -q 220; then
  echo "Port 25 outbound: OPEN"
else
  echo "Port 25 outbound: BLOCKED by the provider (ask them to unblock it)"
fi
echo "danted: running on $PUBIP:$PORT (port-25-only, password required)"
echo "SOCKS5_PROXY value saved to $OUT (not printed)"
