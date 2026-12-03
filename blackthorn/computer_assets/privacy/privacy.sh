#!/usr/bin/env bash
# Blackthorn persistent privacy layer for an OpenHands sandbox.
#
# What it builds (userspace: no kernel WireGuard, no NET_ADMIN needed for the tunnel):
#
#   agent traffic -> Tor (9050 socks / 8118 http) -> wireproxy SOCKS (25344) -> Proton WireGuard -> internet
#
# wireproxy speaks WireGuard entirely in userspace, so the sandbox never needs a tun device; Tor's
# only uplink is that SOCKS port, so "VPN + Tor" is a real chain and not two tools running side by
# side.
#
# The kill switch is an nftables output policy of `drop` that allows only loopback, replies to
# connections we did not open (so the OpenHands control plane keeps working), and UDP to the
# WireGuard endpoint. DNS is redirected to Tor's DNSPort, so name lookups cannot leak either.
#
# Everything except the running processes lives under $STATE_DIR on the persistent workspace disk,
# so pause/resume (or a replacement sandbox restored from checkpoint) keeps binaries, keys and
# configs; `apply` re-creates processes and rules on every boot.
#
# Commands: apply | status | verify | rotate | mode <vpn|vpn+tor> | off | watch
set -uo pipefail
exec </dev/null          # the caller's stdin is a pipe that must never be inherited by a daemon

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
MODE="${BT_MODE:-vpn+tor}"
KILL="${BT_KILL_SWITCH:-1}"
WP_VERSION="1.1.3"
WP_SHA256="e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c"
WP_SOCKS_PORT=25344
WP_HTTP_PORT=25345
TOR_SOCKS_PORT=9050
TOR_DNS_PORT=5353
TOR_CONTROL_PORT=9051
PRIVOXY_PORT=8118
BIN="$STATE_DIR/bin"
WP_CONF="$STATE_DIR/proton.conf"
TORRC="$STATE_DIR/torrc"
STATUS="$STATE_DIR/status.json"
SCRIPT="$(readlink -f "${BASH_SOURCE[0]:-$0}")"

mkdir -p "$STATE_DIR" "$BIN" "$STATE_DIR/tor-data"
[ -f "$STATE_DIR/mode" ] && MODE="$(cat "$STATE_DIR/mode")"
# The WireGuard profile and mode live in a 0600 file so no secret ever appears on a command line
# (the agent server records the commands it runs).
if [ -f "$STATE_DIR/profile.env" ]; then set -a; . "$STATE_DIR/profile.env"; set +a; fi
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$STATE_DIR/privacy.log"; }

need_root() {
  if [ "$(id -u)" != "0" ]; then
    echo "privacy.sh: needs root (run through sudo)" >&2
    exit 3
  fi
}

as_root() {
  if [ "$(id -u)" = "0" ]; then "$@"; else sudo -n "$@"; fi
}

# ---------------------------------------------------------------------------- config files
write_configs() {
  local key="${BT_PROTON_PRIVATE_KEY:-}" addr="${BT_PROTON_ADDRESS:-10.2.0.2/32}"
  local dns="${BT_PROTON_DNS:-10.2.0.1}" peer="${BT_PROTON_PEER_PUBLIC_KEY:-}"
  local endpoint="${BT_PROTON_ENDPOINT:-}"
  if [ -z "$key" ] || [ -z "$peer" ] || [ -z "$endpoint" ]; then
    log "no Proton WireGuard profile configured (BT_PROTON_PRIVATE_KEY / BT_PROTON_PEER_PUBLIC_KEY / BT_PROTON_ENDPOINT)"
    return 1
  fi
  umask 077
  cat > "$WP_CONF" <<EOF
[Interface]
PrivateKey = $key
Address = ${addr%%,*}
DNS = ${dns%%,*}

[Peer]
PublicKey = $peer
Endpoint = $endpoint
AllowedIPs = 0.0.0.0/0
PersistentKeepalive = 25

[Socks5]
BindAddress = 127.0.0.1:$WP_SOCKS_PORT

[http]
BindAddress = 127.0.0.1:$WP_HTTP_PORT
EOF
  chmod 600 "$WP_CONF"
  cat > "$TORRC" <<EOF
# IsolateSOCKSAuth gives every SOCKS username its own circuit, so the browser, the agent's
# fetches and a one-off request cannot be tied together by sharing an exit. IsolateDestAddr
# keeps different destinations off the same circuit for the same reason.
SocksPort 127.0.0.1:$TOR_SOCKS_PORT IsolateSOCKSAuth IsolateDestAddr
HTTPTunnelPort 127.0.0.1:8119 IsolateSOCKSAuth
SafeLogging 1
DNSPort 127.0.0.1:$TOR_DNS_PORT
Socks5Proxy 127.0.0.1:$WP_SOCKS_PORT
ControlPort 127.0.0.1:$TOR_CONTROL_PORT
CookieAuthentication 1
CookieAuthFile $STATE_DIR/tor-cookie
CookieAuthFileGroupReadable 0
# Fresh circuits every five minutes, so two visits an hour apart do not share an exit.
MaxCircuitDirtiness 300
NewCircuitPeriod 60
AutomapHostsOnResolve 1
VirtualAddrNetworkIPv4 10.192.0.0/10
ClientUseIPv6 0
ExcludeNodes ${BT_EXCLUDE_NODES:-\{us\}}
User openhands
Log notice file $STATE_DIR/tor.log
DataDirectory $STATE_DIR/tor-data
EOF
  # Bridges hide the fact that this machine uses Tor from the network it sits on. They cannot be
  # fetched anonymously (rdsys hands them out per requester), so they are opt-in: supply the lines
  # the Tor Project gave you in BT_TOR_BRIDGES and they are written into the config verbatim.
  if [ -n "${BT_TOR_BRIDGES:-}" ]; then
    {
      echo "UseBridges 1"
      echo "ClientTransportPlugin obfs4 exec /usr/bin/obfs4proxy"
      printf '%s' "$BT_TOR_BRIDGES" | tr ',;' '\n\n' | sed '/^[[:space:]]*$/d; s/^/Bridge /'
    } >> "$TORRC"
    log "bridges: $(printf '%s' "$BT_TOR_BRIDGES" | tr ',;' '\n\n' | sed '/^[[:space:]]*$/d' | grep -c .) line(s) configured"
  fi
  chmod 600 "$TORRC"
  return 0
}

# ---------------------------------------------------------------------------- binaries
# `command -v tor` is not proof: a dpkg -i without its dependencies leaves a binary that exits
# with "error while loading shared libraries". Run them instead.
bins_ok() {
  command -v tor >/dev/null 2>&1 && tor --version >/dev/null 2>&1 \
    && command -v privoxy >/dev/null 2>&1 && privoxy --version >/dev/null 2>&1
}

missing_libs() { ldd "$(command -v tor)" 2>/dev/null | awk '/not found/{printf "%s ", $1}'; }

install_bins() {
  if [ ! -x "$BIN/wireproxy" ]; then
    local tmp="$STATE_DIR/wireproxy.tgz"
    if ! curl -fsSL --max-time 120 -o "$tmp" \
        "https://github.com/pufferffish/wireproxy/releases/download/v${WP_VERSION}/wireproxy_linux_amd64.tar.gz"; then
      log "wireproxy download failed"
      return 1
    fi
    if [ "$(sha256sum "$tmp" | cut -d' ' -f1)" != "$WP_SHA256" ]; then
      log "wireproxy checksum mismatch; refusing to install"
      rm -f "$tmp"
      return 1
    fi
    tar xzf "$tmp" -C "$BIN" wireproxy && chmod 755 "$BIN/wireproxy" && rm -f "$tmp"
  fi
  local debdir="$STATE_DIR/debs"
  if ! bins_ok; then
    # A rebooted container has no tor or privoxy, and apt needs the network to fetch them. The
    # whole dependency closure is cached on the volume, because dpkg -i cannot resolve a missing
    # library offline - that is exactly how tor came up broken with libevent absent.
    if ls "$debdir"/*.deb >/dev/null 2>&1; then
      log "installing tor/privoxy and their dependencies from the cached packages"
      as_root dpkg -i "$debdir"/*.deb >/dev/null 2>&1 || true
      as_root ldconfig >/dev/null 2>&1 || true
    fi
    if ! bins_ok; then
      log "installing tor/privoxy from the archive"
      as_root apt-get update -qq >/dev/null 2>&1
      as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tor privoxy iproute2 >/dev/null 2>&1
      # Best effort and separate: a missing bridge transport must never stop the plain chain installing.
      as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq obfs4proxy >/dev/null 2>&1 || true
      as_root ldconfig >/dev/null 2>&1 || true
    fi
    mkdir -p "$debdir"
    # Cache the closure, not just the two packages: whatever apt fetched is what a reboot needs.
    as_root sh -c "cp -n /var/cache/apt/archives/*.deb '$debdir'/ 2>/dev/null" || true
    as_root chown openhands:openhands "$debdir" 2>/dev/null || true
  fi
  if ! bins_ok; then
    log "tor/privoxy do not run; tor is missing: $(missing_libs)"
    return 1
  fi
}

# ---------------------------------------------------------------------------- processes
# pgrep counts unreaped zombies, which stay visible after a killed tunnel. Treat only a live
# (non-Z) process as running, or a watcher can decide the tunnel exists when it does not.
wp_running() { ps -C wireproxy -o stat= 2>/dev/null | grep -qv '^Z'; }

start_wp() {
  # Already tunnelling: leave it alone. Re-creating a healthy tunnel drops every open connection.
  # The log keeps every line it ever wrote, so one old "Received handshake response" made this
  # check pass forever while the handshake had stopped completing - the tunnel stayed dead across
  # every apply. Ask the tunnel to carry a request instead.
  if wp_running && port_up "$WP_SOCKS_PORT" && tunnel_ok; then
    return 0
  fi
  # A stopped or hung process ignores SIGTERM and keeps the SOCKS port, so the replacement cannot
  # bind: continue it, give it a second to act on SIGTERM, then escalate.
  # Match the process name, never the command line: `pkill -f` also matches any shell or editor
  # whose arguments merely mention the path, and killed a live session that way.
  pkill -CONT -x wireproxy >/dev/null 2>&1
  pkill -x wireproxy >/dev/null 2>&1
  sleep 1
  pkill -9 -x wireproxy >/dev/null 2>&1
  sleep 0.3
  : > "$STATE_DIR/wireproxy.log"
  setsid "$BIN/wireproxy" -c "$WP_CONF" >> "$STATE_DIR/wireproxy.log" 2>&1 < /dev/null 9>&- &
  # Ready means it carries a request, not that it logged a handshake line.
  for _ in $(seq 1 30); do
    tunnel_ok && return 0
    sleep 1
  done
  grep -q "Received handshake response" "$STATE_DIR/wireproxy.log" 2>/dev/null && return 0
  log "wireproxy did not complete a WireGuard handshake"
  return 1
}

start_tor() {
  if pgrep -x tor >/dev/null 2>&1 && grep -q "Bootstrapped 100%" "$STATE_DIR/tor.log" 2>/dev/null; then
    return 0
  fi
  pkill -x tor >/dev/null 2>&1
  sleep 0.5
  : > "$STATE_DIR/tor.log"; : > "$STATE_DIR/tor.out"
  # tor drops to the sandbox user before opening its log, so root-owned files make it refuse to
  # start ("Couldn't open file for 'Log notice file'", found live on 1.63.1).
  chown openhands:openhands "$STATE_DIR/tor.log" "$STATE_DIR/tor.out" 2>/dev/null || true
  setsid tor -f "$TORRC" >> "$STATE_DIR/tor.out" 2>&1 < /dev/null 9>&- &
  for _ in $(seq 1 90); do
    grep -q "Bootstrapped 100%" "$STATE_DIR/tor.log" 2>/dev/null && return 0
    sleep 1
  done
  log "tor did not finish bootstrapping"
  return 1
}

ensure_privoxy_user() {
  id privoxy >/dev/null 2>&1 && return 0
  as_root useradd --system --no-create-home --shell /usr/sbin/nologin privoxy >/dev/null 2>&1 \
    || as_root adduser --system --no-create-home --disabled-login --group privoxy >/dev/null 2>&1 || true
  id privoxy >/dev/null 2>&1
}

start_privoxy() {
  port_up "$PRIVOXY_PORT" && return 0
  as_root pkill -x privoxy >/dev/null 2>&1
  sleep 0.3
  # dpkg -i does not always run the postinst that creates this user, and without it privoxy exits
  # with "User 'privoxy' not found". Create it ourselves, and start as root only if that fails.
  local as_user=""
  if ensure_privoxy_user; then as_user="--user privoxy"; else log "no privoxy user; starting as root"; fi
  as_root mkdir -p /etc/privoxy
  printf 'listen-address 127.0.0.1:%s\nforward-socks5t / 127.0.0.1:%s .\n' "$PRIVOXY_PORT" "$TOR_SOCKS_PORT" \
    | as_root tee /etc/privoxy/config >/dev/null
  # The daemon drops privileges before it opens the config, so root-only perms are a fatal error.
  as_root chmod 755 /etc/privoxy
  as_root chmod 644 /etc/privoxy/config
  setsid privoxy $as_user /etc/privoxy/config >/dev/null 2>&1 < /dev/null 9>&- &
  sleep 1.5
  port_up "$PRIVOXY_PORT"
}

# ---------------------------------------------------------------------------- kill switch
endpoint_ip() { awk -F'Endpoint *= *' '/^Endpoint/{print $2}' "$WP_CONF" | sed 's/^\[//; s/\].*//' | cut -d: -f1 | tr -d ' '; }
endpoint_port() { awk -F'Endpoint *= *' '/^Endpoint/{print $2}' "$WP_CONF" | awk -F: '{print $NF}' | tr -d ' '; }

apply_kill() {
  local ip port
  ip="$(endpoint_ip)"
  port="$(endpoint_port)"
  [ -n "$ip" ] && [ -n "$port" ] || { log "cannot read the WireGuard endpoint; kill switch not applied"; return 1; }
  as_root nft delete table inet blackthorn >/dev/null 2>&1
  as_root nft -f - <<EOF
table inet blackthorn {
  chain dnsnat {
    type nat hook output priority -100; policy accept;
    udp dport 53 redirect to :$TOR_DNS_PORT
    tcp dport 53 redirect to :$TOR_DNS_PORT
  }
  chain in {
    type filter hook input priority 0; policy drop;
    iifname "lo" accept
    ct state established,related accept
    # The platform reaches the agent server, the editor proxy and the worker apps from its own
    # private network. Allow exactly those ports from RFC1918 and drop every other inbound packet:
    # the container has no other legitimate listener, so anything else is unsolicited.
    ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport { 60000, 60001, 12000, 12001 } accept
    icmp type echo-request accept
  }
  chain out {
    type filter hook output priority 0; policy drop;
    oifname "lo" accept
    ct state established,related accept
    ip daddr 127.0.0.0/8 accept
    ip6 daddr ::1 accept
    # Host and cloud infrastructure: link-local (metadata), RFC1918, CGNAT, and IPv6 link-local.
    # Nothing this machine legitimately talks to lives there — DNS is redirected to loopback and the
    # tunnel is userspace — so a new connection to any of it is a leak or an escape attempt.
    ip daddr 169.254.0.0/16 drop
    ip daddr 10.0.0.0/8 drop
    ip daddr 172.16.0.0/12 drop
    ip daddr 192.168.0.0/16 drop
    ip daddr 100.64.0.0/10 drop
    ip6 daddr fe80::/10 drop
    ip daddr $ip udp dport $port accept
  }
}
EOF
  as_root nft list table inet blackthorn >/dev/null 2>&1
}

drop_kill() { as_root nft delete table inet blackthorn >/dev/null 2>&1; return 0; }

# ---------------------------------------------------------------------------- dns
dns_on() {
  [ -f "$STATE_DIR/resolv.conf.bak" ] || as_root cp /etc/resolv.conf "$STATE_DIR/resolv.conf.bak" 2>/dev/null
  printf 'nameserver 127.0.0.1\noptions edns0 single-request-reopen\n' | as_root tee /etc/resolv.conf >/dev/null
}

dns_off() { [ -f "$STATE_DIR/resolv.conf.bak" ] && as_root cp "$STATE_DIR/resolv.conf.bak" /etc/resolv.conf; }

# ---------------------------------------------------------------------------- proxy env
write_proxy_env() {
  local socks http
  if [ "$MODE" = "vpn+tor" ]; then
    socks="socks5h://127.0.0.1:$TOR_SOCKS_PORT"; http="http://127.0.0.1:$PRIVOXY_PORT"
  else
    socks="socks5h://127.0.0.1:$WP_SOCKS_PORT"; http="http://127.0.0.1:$WP_HTTP_PORT"
  fi
  cat > "$STATE_DIR/proxy.env" <<EOF
# Generated by blackthorn privacy.sh — do not edit by hand.
export ALL_PROXY=$socks
export all_proxy=$socks
export HTTP_PROXY=$http
export HTTPS_PROXY=$http
export http_proxy=$http
export https_proxy=$http
export TZ=UTC
export LANG=C.UTF-8
export LC_ALL=C.UTF-8
export NO_PROXY=localhost,127.0.0.1,::1
export no_proxy=localhost,127.0.0.1,::1
export BLACKTHORN_PRIVACY_MODE=$MODE
EOF
  chmod 644 "$STATE_DIR/proxy.env"
}

# Package managers do not read HTTP_PROXY from the parent shell: pip, npm, git, apt, curl and
# wget each keep their own configuration, and an install started from a fresh exec session has
# none of the layer's variables. With the kill switch up, that made every install the agent
# attempted fail with a connect timeout. These files put every installer inside the tunnel
# instead, and ``off`` removes them so an unprotected machine does not inherit a dead proxy.
write_installer_proxy() {
  local http="$1"
  as_root mkdir -p /etc/apt/apt.conf.d
  printf '[global]\nproxy = %s\n' "$http" | as_root tee /etc/pip.conf >/dev/null
  printf 'proxy=%s\nhttps-proxy=%s\n' "$http" "$http" | as_root tee /etc/npmrc >/dev/null
  printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' "$http" "$http" \
    | as_root tee /etc/apt/apt.conf.d/99blackthorn-proxy >/dev/null
  as_root git config --system http.proxy "$http" 2>/dev/null || true
  as_root git config --system https.proxy "$http" 2>/dev/null || true
  printf 'export HTTP_PROXY=%s\nexport HTTPS_PROXY=%s\nexport ALL_PROXY=%s\n' "$http" "$http" "$http" \
    | as_root tee /etc/profile.d/99-blackthorn-proxy.sh >/dev/null
  # sudo's umask is 077, so tee creates root-only files the agent user cannot read: pip then
  # silently ignores its config and every install times out again. Make them world-readable.
  as_root chmod 644 /etc/pip.conf /etc/npmrc /etc/apt/apt.conf.d/99blackthorn-proxy \
    /etc/profile.d/99-blackthorn-proxy.sh
  local home
  for home in /root /home/openhands; do
    [ -d "$home" ] || continue
    as_root mkdir -p "$home/.config/pip"
    printf '[global]\nproxy = %s\n' "$http" | as_root tee "$home/.config/pip/pip.conf" >/dev/null
    printf 'proxy=%s\nhttps-proxy=%s\n' "$http" "$http" | as_root tee "$home/.npmrc" >/dev/null
    printf 'proxy = "%s"\n' "$http" | as_root tee "$home/.curlrc" >/dev/null
    printf 'use_proxy = on\nhttp_proxy = %s\nhttps_proxy = %s\n' "$http" "$http" \
      | as_root tee "$home/.wgetrc" >/dev/null
    chown -R openhands:openhands "$home/.config/pip" "$home/.npmrc" "$home/.curlrc" "$home/.wgetrc" 2>/dev/null || true
  done
}

clear_installer_proxy() {
  as_root rm -f /etc/pip.conf /etc/npmrc /etc/apt/apt.conf.d/99blackthorn-proxy \
    /etc/profile.d/99-blackthorn-proxy.sh
  as_root git config --system --unset http.proxy 2>/dev/null || true
  as_root git config --system --unset https.proxy 2>/dev/null || true
  local home
  for home in /root /home/openhands; do
    [ -d "$home" ] || continue
    as_root rm -f "$home/.config/pip/pip.conf" "$home/.npmrc" "$home/.curlrc" "$home/.wgetrc"
  done
}

# ---------------------------------------------------------------------------- status
# A process name is not liveness: a killed daemon stays as a zombie and `pgrep` still matches it,
# which made the report and the watchdog both believe privoxy was serving while nothing listened.
port_up() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

kill_active() { as_root nft list table inet blackthorn >/dev/null 2>&1; }

emit_status() {
  local wp="down" torp="down" pv="down" ks="false" boot exit_ip tor_ip
  port_up "$WP_SOCKS_PORT" && wp="up"
  port_up "$TOR_SOCKS_PORT" && torp="up"
  port_up "$PRIVOXY_PORT" && pv="up"
  kill_active && ks="true"
  boot="$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)"
  exit_ip="$(curl -s --connect-timeout 5 --max-time 12 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
  tor_ip="$(curl -s --connect-timeout 5 --max-time 20 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
  # Right after a boot the tunnel answers but has no circuit yet; measure again rather than report "".
  for _ in 1 2 3; do
    [ -n "$exit_ip" ] && [ -n "$tor_ip" ] && break
    [ "$wp" = up ] && [ -z "$exit_ip" ] && exit_ip="$(curl -s --connect-timeout 5 --max-time 12 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
    [ "$torp" = up ] && [ -z "$tor_ip" ] && tor_ip="$(curl -s --connect-timeout 5 --max-time 20 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
    sleep 2
  done
  printf '{"ok":%s,"mode":"%s","kill_switch":%s,"wireproxy":"%s","tor":"%s","privoxy":"%s","exit_ip":"%s","tor_exit_ip":"%s","dns":"127.0.0.1:%s","boot_id":"%s","endpoint":"%s:%s","applied_at":%s}\n' \
    "$([ "$wp" = up ] && echo true || echo false)" "$MODE" "$ks" "$wp" "$torp" "$pv" \
    "$exit_ip" "$tor_ip" "$TOR_DNS_PORT" "$boot" "$(endpoint_ip)" "$(endpoint_port)" "$(date +%s)" > "$STATUS.tmp"
  chmod 644 "$STATUS.tmp"; chown openhands:openhands "$STATUS.tmp" 2>/dev/null || true
  mv -f "$STATUS.tmp" "$STATUS"
  cat "$STATUS"
}

# Ask Tor for a new circuit (SIGNAL NEWNYM over the control port). Old circuits drain, new
# connections pick a different exit, so two requests do not share an exit node by accident.
rotate() {
  local cookie="$STATE_DIR/tor-cookie"
  [ -f "$cookie" ] || { echo '{"ok":false,"error":"tor control port is not configured"}'; return 1; }
  python3 - "$cookie" "$TOR_CONTROL_PORT" <<'PYEOF'
import binascii, socket, sys
cookie_path, port = sys.argv[1], int(sys.argv[2])
hexc = binascii.hexlify(open(cookie_path, "rb").read()).decode()
s = socket.create_connection(("127.0.0.1", port), timeout=10)
f = s.makefile("rw")
f.write(f"AUTHENTICATE {hexc}\r\n"); f.flush()
auth = f.readline().strip()
if not auth.startswith("250"):
    print('{"ok":false,"error":"control port refused the cookie"}'); sys.exit(1)
f.write("SIGNAL NEWNYM\r\n"); f.flush()
print('{"ok":true,"newnym":%s}' % ("true" if f.readline().startswith("250") else "false"))
PYEOF
}

# ---------------------------------------------------------------------------- leak tests
verify() {
  local direct vpn tor tor_check dns v6 failover_out failover="skipped"
  direct="$(curl -s --connect-timeout 4 --max-time 8 https://api.ipify.org 2>/dev/null || true)"
  vpn="$(curl -s --max-time 25 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
  tor_check="$(curl -s --max-time 40 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://check.torproject.org/api/ip 2>/dev/null || true)"
  tor="$(printf '%s' "$tor_check" | sed -n 's/.*"IP":"\([^"]*\)".*/\1/p')"
  dns="$(curl -sL --max-time 40 -x "http://127.0.0.1:$PRIVOXY_PORT" https://edns.ip-api.com/json 2>/dev/null \
        | sed -n 's/.*"ip": *"\([^"]*\)".*/\1/p' | tail -1)"
  v6="$(curl -s -6 --max-time 8 https://api64.ipify.org 2>/dev/null || true)"
  if [ "$KILL" = "1" ] && kill_active; then
    # Failover: with the tunnel process gone the kill switch must keep holding the door shut.
    pkill -x wireproxy >/dev/null 2>&1
    sleep 2
    failover_out="$(curl -s --max-time 6 https://api.ipify.org 2>/dev/null || true)"
    failover="$([ -z "$failover_out" ] && echo held || echo LEAKED)"
    start_wp >/dev/null 2>&1 && start_tor >/dev/null 2>&1
  fi
  cat > "$STATE_DIR/verify.json.tmp" <<EOF
{"at":$(date +%s),"direct_egress":"$([ -z "$direct" ] && echo blocked || echo "$direct")",
 "vpn_exit_ip":"$vpn","tor_exit_ip":"$tor","tor_confirmed":$([ "$(printf '%s' "$tor_check" | grep -c '"IsTor":true')" -gt 0 ] && echo true || echo false),
 "dns_resolver_ip":"$dns","ipv6_egress":"$([ -z "$v6" ] && echo blocked || echo "$v6")",
 "kill_switch":$(kill_active && echo true || echo false),"kill_switch_failover":"$failover",
 "webrtc":"not applicable: no browser runs on the computer; the chat UI runs in the user's own browser",
 "note":"dns_resolver_ip equal to the VPN/Tor exit means queries are answered inside the tunnel"}
EOF
  chmod 644 "$STATE_DIR/verify.json.tmp"; chown openhands:openhands "$STATE_DIR/verify.json.tmp" 2>/dev/null || true
  mv -f "$STATE_DIR/verify.json.tmp" "$STATE_DIR/verify.json"
  cat "$STATE_DIR/verify.json"
}

# ---------------------------------------------------------------------------- lifecycle
apply() {
  need_root
  # One apply at a time: a boot and a manual mode switch must not fight over the same ports.
  exec 9>"$STATE_DIR/apply.lock"
  if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
    log "another apply is already running; skipping"
    emit_status
    return 0
  fi
  write_configs || { emit_status; return 2; }
  install_bins || log "tor/privoxy/wireproxy not all available"
  # tor drops privileges to the sandbox user and refuses a data directory owned by anyone else.
  chown -R openhands:openhands "$STATE_DIR" 2>/dev/null || true
  chmod 600 "$STATE_DIR/profile.env" "$WP_CONF" "$TORRC" 2>/dev/null || true
  start_wp || log "tunnel is down; kill switch will still fail closed"
  if [ "$MODE" = "vpn+tor" ]; then
    start_tor || log "tor did not bootstrap"
    start_privoxy || log "privoxy did not start"
  fi
  write_proxy_env
  write_installer_proxy "$( [ "$MODE" = "vpn+tor" ] && echo "http://127.0.0.1:$PRIVOXY_PORT" || echo "http://127.0.0.1:$WP_HTTP_PORT" )"
  if [ "$KILL" = "1" ]; then
    apply_kill || log "kill switch could not be installed"
    dns_on
  fi
  # Last, because the interface is touched: the hostname, machine-id, MAC and clock are made
  # generic for this boot. identity.sh puts the old MAC back if the tunnel stops answering.
  if [ -x "$(dirname "$SCRIPT")/identity.sh" ]; then
    bash "$(dirname "$SCRIPT")/identity.sh" apply >/dev/null 2>&1 || log "identity scrub incomplete"
  fi
  # The security policy is applied after the network rules exist, because it verifies them.
  if [ -x "$(dirname "$SCRIPT")/policy.sh" ]; then
    bash "$(dirname "$SCRIPT")/policy.sh" apply >/dev/null 2>&1 || log "policy apply incomplete"
  fi
  emit_status
  start_watch
  return 0
}

# The watchdog must not be a child of this script: bash waits for its children before exiting, and
# the exec channel would then hang until its timeout (found live: apply blocked for 400s).
start_watch() {
  pgrep -f "privacy.sh watch" >/dev/null 2>&1 && return 0
  # 9>&- : the watcher must not inherit the apply lock, or every later apply is skipped as
  # "another apply is already running" for as long as the watcher lives.
  ( setsid bash "$SCRIPT" watch </dev/null >/dev/null 2>&1 9>&- & ) &
  sleep 0.3
  return 0
}

watch() {
  while true; do
    wp_running || start_wp || true
    if [ "$MODE" = "vpn+tor" ]; then
      pgrep -x tor >/dev/null 2>&1 || start_tor || true
      port_up "$PRIVOXY_PORT" || start_privoxy || true
    fi
    if [ "$KILL" = "1" ] && ! kill_active; then apply_kill || true; dns_on; fi
    sleep 30
  done
}

set_mode() {
  local want="${1:-}"
  case "$want" in vpn|vpn+tor) ;; *) echo "mode must be vpn or vpn+tor" >&2; return 2;; esac
  echo "$want" > "$STATE_DIR/mode"
  MODE="$want"
  apply
}

off() {
  drop_kill
  dns_off
  clear_installer_proxy
  pkill -f "privacy.sh watch" >/dev/null 2>&1
  pkill -x wireproxy >/dev/null 2>&1
  pkill -x tor >/dev/null 2>&1
  as_root pkill -x privoxy >/dev/null 2>&1
  log "privacy layer stopped"
}

# Cheap liveness for an external watchdog: listening sockets and the kernel rule, no network calls.
# A full status run costs a curl through the layer; this costs three local checks, so the app can
# poll it often without waking Tor.
# Liveness of the tunnel, not of its socket: WireGuard can stop completing handshakes while the
# process keeps listening, and only a restart brings it back.
tunnel_ok() {
  curl -s -m 8 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org >/dev/null 2>&1
}

probe() {
  local ok=0
  port_up "$TOR_SOCKS_PORT" || { echo "tor socket closed"; ok=1; }
  port_up "$WP_SOCKS_PORT" || { echo "wireproxy socket closed"; ok=1; }
  if [ "$ok" = 0 ] && ! tunnel_ok; then
    # One restart per five minutes: a real Proton outage must not turn into a restart loop.
    local stamp="$STATE_DIR/.tunnel-restart"
    if [ ! -f "$stamp" ] || [ $(( $(date +%s) - $(stat -c %Y "$stamp" 2>/dev/null || echo 0) )) -gt 300 ]; then
      : > "$stamp"
      log "restarting the tunnel: the handshake has stopped completing"
      start_wp >/dev/null 2>&1 || true
      sleep 5
    fi
    if tunnel_ok; then echo "tunnel restarted"; else echo "tunnel does not pass traffic"; ok=1; fi
  fi
  kill_active || { echo "kill switch absent"; ok=1; }
  [ "$ok" = 0 ] && echo "healthy"
  return "$ok"
}

# The environment carries HTTP_PROXY/HTTPS_PROXY/ALL_PROXY (see write_proxy_env), so a plain
# `curl` measures the tunnel even when the caller believes it is testing the clearnet. Clear them
# for every probe and print all four addresses, so the paths can be compared instead of guessed.
paths() {
  local nop='env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY'
  # A fresh Tor circuit can take longer than 25s to build, and a short timeout here reads as a
  # dead path. 60s is enough to tell "slow circuit" from "broken".
  probe() { curl -s -m 60 "$@" https://api.ipify.org 2>/dev/null; }
  printf 'direct (proxy env cleared) : %s\n' "$($nop curl -s -m 8 --noproxy '*' https://api.ipify.org 2>/dev/null || echo BLOCKED)"
  printf 'proton vpn  (127.0.0.1:%s)  : %s\n' "$WP_SOCKS_PORT" "$(probe --socks5-hostname 127.0.0.1:$WP_SOCKS_PORT || echo FAILED)"
  printf 'tor         (127.0.0.1:%s)  : %s\n' "$TOR_SOCKS_PORT" "$(probe --socks5-hostname 127.0.0.1:$TOR_SOCKS_PORT || echo FAILED)"
  printf 'privoxy     (127.0.0.1:%s)  : %s\n' "$PRIVOXY_PORT" "$(probe --proxy http://127.0.0.1:$PRIVOXY_PORT || echo FAILED)"
}

case "${1:-apply}" in
  apply)  apply ;;
  status) emit_status ;;
  probe)  probe ;;
  verify) verify ;;
  rotate) rotate ;;
  paths)  paths ;;
  mode)   set_mode "${2:-}" ;;
  off)    off ;;
  watch)  watch ;;
  *) echo "usage: privacy.sh apply|status|probe|verify|rotate|paths|mode <vpn|vpn+tor>|off|watch" >&2; exit 2 ;;
esac


