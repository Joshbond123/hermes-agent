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
# Commands: apply | status | verify | probe | repair | rotate | mode <vpn|vpn+tor> | off | watch
set -uo pipefail
exec </dev/null          # the caller's stdin is a pipe that must never be inherited by a daemon

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
# Default to the WireGuard exit. A Tor exit is publicly enumerable and is refused outright by many
# services; the Proton exit is a shared datacenter address that still hides the sandbox, without the
# "this is a Tor exit" label. Tor remains available (`mode vpn+tor`) when stronger anonymity matters
# more than compatibility.
MODE="${BT_MODE:-vpn}"
KILL="${BT_KILL_SWITCH:-1}"
WP_VERSION="1.1.3"
WP_SHA256="e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c"
WP_SOCKS_PORT=25344
WP_HTTP_PORT=25345
TOR_SOCKS_PORT=9050
TOR_DNS_PORT=5353
# Every lookup on the machine is sent here. dns_relay.py hands A, AAAA and PTR to Tor's DNSPort and
# carries the types Tor cannot answer (MX, TXT, NS, SRV...) over TLS through Tor's SOCKS port.
DNS_RELAY_PORT=5354
TOR_CONTROL_PORT=9051
PRIVOXY_PORT=8118
# Where the firewall sends the agent runtime's own TLS connections; tunnel_proxy.py carries them into the tunnel.
TUNNEL_PROXY_PORT=25346
# A second relay, for traffic that would otherwise bypass the proxy entirely (curl --noproxy,
# a program with its own stack): it reads the original destination and dials Tor's SOCKS port.
TOR_RELAY_PORT=9041
HOP_PORT=8120
HOP_STATE="$STATE_DIR/exit_hop.json"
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

# ---- one hand on the layer at a time -------------------------------------------------------
# apply, repair and the watchdog all start and stop the same processes, and verify stops the tunnel
# for a moment to test the kill switch. Without a lock they answered each other's work: a leak test
# stopped the tunnel, the watchdog and the control plane saw a dead tunnel and re-applied, the apply
# was followed by a leak test, and that stopped the tunnel again (measured live: fourteen tunnel
# restarts in 65 minutes, every one of them ours).
LAYER_LOCK="$STATE_DIR/apply.lock"
layer_lock() {
  command -v flock >/dev/null 2>&1 || return 0
  exec 9>"$LAYER_LOCK"
  if [ "${1:-0}" = "0" ]; then flock -n 9 && return 0; else flock -w "$1" 9 && return 0; fi
  exec 9>&-
  return 1
}
layer_unlock() { exec 9>&-; return 0; }

# While the marker is fresh the tunnel is down on purpose. A probe waits instead of raising an alarm.
BUSY="$STATE_DIR/.replacing"
busy_on() { date +%s > "$BUSY" 2>/dev/null; return 0; }
busy_off() { rm -f "$BUSY"; return 0; }
layer_busy() {
  local at now
  at="$(cat "$BUSY" 2>/dev/null)"; now="$(date +%s)"
  [ -n "$at" ] && [ $((now - at)) -lt 240 ]
}
wait_not_busy() {
  local i=0
  while layer_busy && [ "$i" -lt "${1:-40}" ]; do sleep 2; i=$((i + 1)); done
  ! layer_busy
}

# Set by the control plane when it refuses the machine; cleared by the next apply. Marked with the
# boot, because a resumed machine starts without any of this.
QUARANTINE="$STATE_DIR/quarantined"
# Which start of this machine is it? The kernel's id belongs to the host: a container that is replaced
# on the same host keeps it, and then the status of the dead layer still counted as "applied". The app
# spent four minutes and more testing a tunnel that was gone before it built a new one. The start time of the
# first process belongs to the container. privacy.py asks the same question with the same words.
boot_id() {
  echo "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown).$(sed 's/.*) //' /proc/1/stat 2>/dev/null | cut -d' ' -f20)"
}
quarantined() { [ "$(cat "$QUARANTINE" 2>/dev/null)" = "$(boot_id)" ]; }

# A daemon outlives the script that started it. The fingerprint of the code it runs is recorded, so
# an updated script replaces it instead of waiting for the next reboot.
code_mark() { sha256sum "$2" 2>/dev/null | cut -c1-16 > "$STATE_DIR/$1.code"; return 0; }
code_current() { [ "$(cat "$STATE_DIR/$1.code" 2>/dev/null)" = "$(sha256sum "$2" 2>/dev/null | cut -c1-16)" ]; }
port_gone() {
  local i=0
  while port_up "$1" && [ "$i" -lt 10 ]; do sleep 0.3; i=$((i + 1)); done
  ! port_up "$1"
}

need_root() {
  if [ "$(id -u)" != "0" ]; then
    echo "privacy.sh: needs root (run through sudo)" >&2
    exit 3
  fi
}

as_root() {
  if [ "$(id -u)" = "0" ]; then "$@"; else sudo -n "$@"; fi
}

# ---------------------------------------------------------------------------- tor's entry guards
# Tor stays with a guard whose connection is up even when it builds no circuit at all; tor_guard.py
# finds such a guard and excludes it (measured: median 7.6 s per connection with it, 0.4 s without).
guard_script() { echo "$(dirname "$SCRIPT")/tor_guard.py"; }
dead_guards() {
  local list; list="$(python3 "$(guard_script)" excluded --state "$STATE_DIR/tor_guards.json" 2>/dev/null)"
  [ -n "$list" ] && printf ',%s' "$list"; return 0
}
tend_guards() {
  [ -f "$(guard_script)" ] || return 0
  local out; out="$(timeout 60 python3 "$(guard_script)" check --control "$TOR_CONTROL_PORT" \
    --cookie "$STATE_DIR/tor-cookie" --state "$STATE_DIR/tor_guards.json" 2>/dev/null)"
  case "$out" in *'"excluded_now": []'*|"") ;; *) log "tor guard that builds no circuits excluded: $out" ;; esac
  return 0
}

# ---------------------------------------------------------------------------- config files
first_of() { printf '%s' "${1%%,*}" | tr -d '[:space:]'; }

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
Address = $(first_of "$addr")
DNS = $(first_of "$dns")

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
ExcludeNodes ${BT_EXCLUDE_NODES:-\{us\}}$(dead_guards)
# A circuit that is not built in 8 s is replaced. The learned timeout reached 60 s after one bad spell.
LearnCircuitBuildTimeout 0
CircuitBuildTimeout 8
CircuitStreamTimeout 10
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
  # A non-secret fingerprint of the whole profile, so the control plane can tell whether the
  # machine is running the profile it configured without shipping any key material back. Only the
  # first address and resolver are used, and the control plane hashes only those: with Proton's
  # "IPv4, IPv6" lines in the profile the two never agreed, and a passing proof never counted.
  printf '%s' "$endpoint|$peer|$(first_of "$addr")|$(first_of "$dns")|$MODE|$KILL" | hash_text > "$STATE_DIR/profile.id"
  chmod 600 "$STATE_DIR/profile.id"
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
  local debdir="$STATE_DIR/debs" fetched=/var/cache/blackthorn-debs
  # The image deletes apt's own archive folder after every install (docker-clean), so the packages
  # were gone before they could be kept and each restart downloaded them again. Fetch to our own.
  local get="env DEBIAN_FRONTEND=noninteractive apt-get -o Dir::Cache::archives=$fetched install -y -qq"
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
      as_root mkdir -p "$fetched/partial"
      as_root $get tor privoxy iproute2 >/dev/null 2>&1
      # Best effort and separate: a missing bridge transport must never stop the plain chain installing.
      as_root $get obfs4proxy >/dev/null 2>&1 || true
      # dig is the first thing asked for on a fresh machine; the full toolset takes minutes longer.
      as_root $get --no-install-recommends bind9-dnsutils >/dev/null 2>&1 || true
      as_root ldconfig >/dev/null 2>&1 || true
    fi
    mkdir -p "$debdir"
    # Cache the closure, not just the two packages: whatever apt fetched is what a reboot needs.
    as_root sh -c "cp -n $fetched/*.deb '$debdir'/ 2>/dev/null; rm -rf $fetched" || true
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
tor_running() { ps -C tor -o stat= 2>/dev/null | grep -qv '^Z'; }

start_wp() {
  # Already tunnelling: leave it alone. Re-creating a healthy tunnel drops every open connection.
  # The log keeps every line it ever wrote, so one old "Received handshake response" made this
  # check pass forever while the handshake had stopped completing - the tunnel stayed dead across
  # every apply. Ask the tunnel to carry a request instead.
  if wp_running && port_up "$WP_SOCKS_PORT"; then
    if tunnel_ok; then
      tunnel_fail_reset
      return 0
    fi
    # Up, but one test request failed. That is not evidence against a running tunnel: count it and
    # let the callers (watch, probe, apply) decide after the sustained-failure policy above.
    if ! tunnel_restart_due; then
      log "tunnel is up but a test request failed ($(tunnel_fail_bump)/$TUNNEL_FAIL_N); keeping the running tunnel"
      return 0
    fi
    log "replacing the tunnel: $TUNNEL_FAIL_N consecutive test requests failed"
    tunnel_restart_mark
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
    tunnel_ok && { tunnel_fail_reset; return 0; }
    sleep 1
  done
  if grep -q "Received handshake response" "$STATE_DIR/wireproxy.log" 2>/dev/null; then
    log "wireproxy completed the WireGuard handshake but no request passed through it within 30s"
  else
    log "wireproxy did not complete a WireGuard handshake within 30s (endpoint, peer key or network)"
  fi
  return 1
}

start_tor() {
  local i
  if tor_running && grep -q "Bootstrapped 100%" "$STATE_DIR/tor.log" 2>/dev/null; then
    return 0
  fi
  pkill -x tor >/dev/null 2>&1
  sleep 0.5
  : > "$STATE_DIR/tor.log"; : > "$STATE_DIR/tor.out"
  # tor drops to the sandbox user before opening its log, so root-owned files make it refuse to
  # start ("Couldn't open file for 'Log notice file'", found live on 1.63.1).
  chown openhands:openhands "$STATE_DIR/tor.log" "$STATE_DIR/tor.out" 2>/dev/null || true
  setsid tor -f "$TORRC" >> "$STATE_DIR/tor.out" 2>&1 < /dev/null 9>&- &
  for i in $(seq 1 90); do
    grep -q "Bootstrapped 100%" "$STATE_DIR/tor.log" 2>/dev/null && { tend_guards; return 0; }
    # A bad guard can also be what holds the start up.
    case "$i" in 25|60) tend_guards ;; esac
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

privoxy_front() { sed -n 's/^forward-socks5t .*127\.0\.0\.1:\([0-9]*\) .*/\1/p' /etc/privoxy/config 2>/dev/null | head -1; }

start_privoxy() {
  # Upstream is the exit hop when it is up, Tor otherwise: the hop is the same SOCKS5 protocol in
  # front of the same Tor, so the only difference is that the connection keeps going past the exit.
  local upstream="$TOR_SOCKS_PORT"
  hop_up && upstream="$HOP_PORT"
  # Serving, and in front of the right thing: leave it alone, a restart drops every open download.
  # In front of the wrong thing (it started before the hop did) it would end at a Tor exit for ever.
  port_up "$PRIVOXY_PORT" && [ "$(privoxy_front)" = "$upstream" ] && return 0
  as_root pkill -x privoxy >/dev/null 2>&1
  port_gone "$PRIVOXY_PORT" || as_root pkill -9 -x privoxy >/dev/null 2>&1
  sleep 0.3
  # dpkg -i does not always run the postinst that creates this user, and without it privoxy exits
  # with "User 'privoxy' not found". Create it ourselves, and start as root only if that fails.
  local as_user=""
  if ensure_privoxy_user; then as_user="--user privoxy"; else log "no privoxy user; starting as root"; fi
  as_root mkdir -p /etc/privoxy
  printf 'listen-address 127.0.0.1:%s\nforward-socks5t / 127.0.0.1:%s .\nmax-client-connections 512\n' "$PRIVOXY_PORT" "$upstream" \
    | as_root tee /etc/privoxy/config >/dev/null
  # The daemon drops privileges before it opens the config, so root-only perms are a fatal error.
  as_root chmod 755 /etc/privoxy
  as_root chmod 644 /etc/privoxy/config
  setsid privoxy $as_user /etc/privoxy/config >/dev/null 2>&1 < /dev/null 9>&- &
  sleep 1.5
  port_up "$PRIVOXY_PORT"
}

# vpn mode proxies through wireproxy's HTTP port, so a privoxy left over from a previous
# vpn+tor apply is a second, unused listener on the loopback interface. Stop it so the machine
# exposes exactly the path the current mode describes.
stop_privoxy() {
  port_up "$PRIVOXY_PORT" || return 0
  as_root pkill -x privoxy >/dev/null 2>&1
  sleep 0.3
  ! port_up "$PRIVOXY_PORT"
}

# ---------------------------------------------------------------------------- kill switch
proxy_running() { port_up "$TUNNEL_PROXY_PORT"; }

start_tunnel_proxy() {
  local code; code="$(dirname "$SCRIPT")/tunnel_proxy.py"
  if proxy_running; then
    code_current tunnel_proxy "$code" && return 0
    pkill -f "tunnel_proxy.py serve --listen 127.0.0.1:$TUNNEL_PROXY_PORT" >/dev/null 2>&1
    port_gone "$TUNNEL_PROXY_PORT"
  fi
  code_mark tunnel_proxy "$code"
  setsid python3 "$(dirname "$SCRIPT")/tunnel_proxy.py" serve --listen "127.0.0.1:$TUNNEL_PROXY_PORT" \
    --socks "127.0.0.1:$WP_SOCKS_PORT" >> "$STATE_DIR/tunnel_proxy.log" 2>&1 < /dev/null 9>&- &
  local i=0
  while [ "$i" -lt 10 ]; do
    proxy_running && return 0
    sleep 0.5
    i=$((i + 1))
  done
  log "tunnel proxy did not start"
  return 1
}

dns_relay_script() { echo "$(dirname "$SCRIPT")/dns_relay.py"; }

# A listening port is not an answer: a relay that hangs would take every lookup with it.
dns_relay_ok() { port_up "$DNS_RELAY_PORT" && python3 "$(dns_relay_script)" check --port "$DNS_RELAY_PORT" >/dev/null 2>&1; }

start_dns_relay() {
  local code i=0; code="$(dns_relay_script)"
  [ -f "$code" ] || return 1
  if port_up "$DNS_RELAY_PORT"; then
    code_current dns_relay "$code" && { dns_relay_ok || dns_relay_ok; } && return 0
    stop_dns_relay
    port_gone "$DNS_RELAY_PORT"
  fi
  code_mark dns_relay "$code"
  setsid python3 "$code" serve --listen "127.0.0.1:$DNS_RELAY_PORT" --tor-dns "$TOR_DNS_PORT" \
    --socks "$TOR_SOCKS_PORT" >> "$STATE_DIR/dns_relay.log" 2>&1 < /dev/null 9>&- &
  while [ "$i" -lt 10 ]; do
    dns_relay_ok && return 0
    sleep 0.5
    i=$((i + 1))
  done
  log "dns relay did not start; only address lookups will be answered"
  return 1
}

stop_dns_relay() {
  pkill -f "dns_relay.py serve --listen 127.0.0.1:$DNS_RELAY_PORT" >/dev/null 2>&1 || true
  return 0
}

# Where the firewall sends lookups: the relay, or Tor's own port when the relay is not there. Both are
# on the loopback and both only speak to Tor, so the choice decides what can be asked, not what leaks.
dns_front() { if port_up "$DNS_RELAY_PORT"; then echo "$DNS_RELAY_PORT"; else echo "$TOR_DNS_PORT"; fi; }

# Point the two lookup rules at the right port, in one transaction that touches no other rule: the
# table is never absent, so there is no moment without the kill switch.
dns_point() {
  local want rules
  want="$(dns_front)"
  rules="$(as_root nft -a list chain inet blackthorn dnsnat 2>/dev/null)" || return 0
  printf '%s\n' "$rules" | grep -q "udp dport 53 redirect to :$want " && return 0
  printf '%s\n' "$rules" \
    | sed -n "s/^[[:space:]]*\(udp\|tcp\) dport 53 redirect to .* # handle \([0-9]*\)\$/replace rule inet blackthorn dnsnat handle \2 \1 dport 53 redirect to :$want/p" \
    | as_root nft -f - && log "lookups are now answered on port $want"
}

# Traffic that ignores the proxy still has to leave through Tor. This relay is the transparent
# path: nftables redirects the connection here, the relay recovers the address the program meant
# to reach and dials it through Tor's SOCKS port.
tor_relay_running() { port_up "$TOR_RELAY_PORT"; }

start_tor_relay() {
  # A program that ignores the proxy environment is still sent to the same front, so it cannot end
  # at a different exit than a proxied program.
  local socks="$TOR_SOCKS_PORT" code
  hop_up && socks="$HOP_PORT"
  code="$(dirname "$SCRIPT")/tunnel_proxy.py"
  if tor_relay_running; then
    [ "$(cat "$STATE_DIR/tor_relay.front" 2>/dev/null)" = "$socks" ] && code_current tor_relay "$code" && return 0
    stop_tor_relay
    port_gone "$TOR_RELAY_PORT"
  fi
  code_mark tor_relay "$code"
  echo "$socks" > "$STATE_DIR/tor_relay.front"
  setsid python3 "$(dirname "$SCRIPT")/tunnel_proxy.py" serve --listen "127.0.0.1:$TOR_RELAY_PORT" \
    --socks "127.0.0.1:$socks" >> "$STATE_DIR/tor_relay.log" 2>&1 < /dev/null 9>&- &
  local i=0
  while [ "$i" -lt 10 ]; do
    tor_relay_running && return 0
    sleep 0.5
    i=$((i + 1))
  done
  log "tor relay did not start"
  return 1
}

stop_tor_relay() {
  pkill -f "tunnel_proxy.py serve --listen 127.0.0.1:$TOR_RELAY_PORT" >/dev/null 2>&1 || true
  return 0
}

# The last hop: Tor, then a public proxy, so the address a site sees belongs to neither the machine,
# nor the Proton uplink, nor a Tor exit. exit_hop.py speaks SOCKS5 on the loopback; privoxy and the
# relay dial it exactly where they used to dial Tor, so every path on the machine ends the same way.
hop_up() { port_up "$HOP_PORT"; }

hop_script() { echo "$(dirname "$SCRIPT")/exit_hop.py"; }

start_hop() {
  if hop_up; then
    code_current exit_hop "$(hop_script)" && return 0
    log "the exit hop runs an older version of its script; restarting it"
    stop_hop
    port_gone "$HOP_PORT"
  fi
  [ -f "$(hop_script)" ] || { log "exit hop script is missing; the chain will end at the Tor exit"; return 1; }
  # One tourniquet for a slow list: the hop starts serving immediately and fills its pool in the
  # background, so a dead proxy list can never hold up the machine's internet.
  # BT_EXIT_PROXIES (from profile.env) names exits the owner pays for or hosts; the hop prefers them
  # over anything it finds in a public list.
  code_mark exit_hop "$(hop_script)"
  setsid env BT_EXIT_PROXIES="${BT_EXIT_PROXIES:-}" \
    python3 "$(hop_script)" serve --listen "127.0.0.1:$HOP_PORT" \
    --tor "127.0.0.1:$TOR_SOCKS_PORT" --state "$HOP_STATE" \
    >> "$STATE_DIR/exit_hop.log" 2>&1 < /dev/null 9>&- &
  local i=0
  while [ "$i" -lt 12 ]; do
    hop_up && {
      log "exit hop listening on $HOP_PORT"
      # Written by root, read by the panel: the log and the pool must not be root-only.
      chmod 644 "$STATE_DIR/exit_hop.log" "$HOP_STATE" 2>/dev/null || true
      chown openhands:openhands "$STATE_DIR/exit_hop.log" "$HOP_STATE" 2>/dev/null || true
      return 0
    }
    sleep 0.5
    i=$((i + 1))
  done
  log "exit hop did not start; traffic will use the Tor exit"
  return 1
}

stop_hop() {
  pkill -f "exit_hop.py serve --listen 127.0.0.1:$HOP_PORT" >/dev/null 2>&1 || true
  return 0
}

# The address the proxy hands back is the one services must see. Measured through the hop itself,
# never inferred from a config file: a listening hop with a dead upstream is still a dead chain.
# Cheap and offline: the hop's own state, which is what the panel polls. No curl, so a dashboard
# refresh costs nothing and cannot make the machine look slow.
hop_report() {
  local up="false" state="{}"
  hop_up && up="true"
  [ -f "$(hop_script)" ] && state="$(python3 "$(hop_script)" status --state "$HOP_STATE" 2>/dev/null || echo "{}")"
  printf '{"up":%s,"state":%s}\n' "$up" "$state"
}

hop_exit_ip() {
  hop_up || { echo ""; return 0; }
  # Two attempts: the first connection through a fresh proxy pays the Tor circuit plus the proxy
  # handshake plus TLS, which can outlast a single timeout right after an apply.
  local i=0 out=""
  while [ "$i" -lt 2 ]; do
    out="$(curl -q -s --connect-timeout 8 --max-time 30 --socks5-hostname "127.0.0.1:$HOP_PORT" \
      https://api.ipify.org 2>/dev/null || true)"
    [ -n "$out" ] && break
    i=$((i + 1))
  done
  printf '%s' "$out"
}

# A connection the agent runtime opened before the rules existed keeps its route until it is
# closed. Closing it is safe: the runtime opens it again, and this time the firewall sends it
# through the tunnel.
reroute_runtime_tls() {
  local moved
  moved="$(python3 "$(dirname "$SCRIPT")/tunnel_proxy.py" reroute 2>/dev/null | sed -n 's/.*"closed": *\([0-9]*\).*/\1/p')"
  if [ -n "$moved" ] && [ "$moved" != "0" ]; then log "moved $moved open TLS connection(s) of the agent runtime into the tunnel"; fi
  return 0
}

endpoint_ip() { awk -F'Endpoint *= *' '/^Endpoint/{print $2}' "$WP_CONF" | sed 's/^\[//; s/\].*//' | cut -d: -f1 | tr -d ' '; }
endpoint_port() { awk -F'Endpoint *= *' '/^Endpoint/{print $2}' "$WP_CONF" | awk -F: '{print $NF}' | tr -d ' '; }

apply_kill() {
  local ip port
  ip="$(endpoint_ip)"
  port="$(endpoint_port)"
  [ -n "$ip" ] && [ -n "$port" ] || { log "cannot read the WireGuard endpoint; kill switch not applied"; return 1; }
  # Where unproxied TCP goes. With Tor as the exit it goes to the Tor relay, so a program that
  # ignores the proxy cannot leave by the VPN instead; in plain vpn mode the tunnel's own proxy
  # keeps that traffic on the VPN. Root stays unredirected in both modes: the leak probe runs as
  # root and must keep measuring the rule, not the relay.
  local redirect_to="$TUNNEL_PROXY_PORT"
  if [ "$MODE" = "vpn+tor" ]; then
    redirect_to="$TOR_RELAY_PORT"
  fi
  local dns_to; dns_to="$(dns_front)"
  as_root nft delete table inet blackthorn >/dev/null 2>&1
  as_root nft -f - <<EOF
table inet blackthorn {
  chain dnsnat {
    type nat hook output priority -100; policy accept;
    udp dport 53 redirect to :$dns_to
    tcp dport 53 redirect to :$dns_to
    # The agent runtime starts before this layer exists and opens its own TLS to its controller
    # without using the proxy. Those are the only connections a regular user makes unproxied, so
    # send them through the tunnel instead of letting them leave directly. Root is not redirected:
    # the leak check's own direct probe runs as root and must keep measuring the rule, not the relay.
    # Every port, not just 443: the exit is a property of the machine, not of one well-known port.
    # DNS (53) is handled by the rule above.
    meta skuid != 0 ip daddr != { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16 } tcp dport != 53 redirect to :$redirect_to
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
  # Three tries: a lookup rides a Tor circuit, and one slow circuit must not read as "no such host".
  printf 'nameserver 127.0.0.1\noptions edns0 single-request-reopen timeout:5 attempts:3\n' | as_root tee /etc/resolv.conf >/dev/null
}

# Every lookup goes to the local resolver, and only there.
dns_is_local() {
  grep -qE '^nameserver' /etc/resolv.conf 2>/dev/null \
    && ! grep -E '^nameserver' /etc/resolv.conf 2>/dev/null | grep -vq '127\.0\.0\.1'
}

# Does a name resolve? Two names, because one dead zone is not a dead resolver.
dns_answers() {
  local i=0
  while [ "$i" -lt "${1:-3}" ]; do
    getent ahostsv4 example.com >/dev/null 2>&1 && return 0
    getent ahostsv4 cloudflare.com >/dev/null 2>&1 && return 0
    sleep 1
    i=$((i + 1))
  done
  return 1
}

dns_off() { [ -f "$STATE_DIR/resolv.conf.bak" ] && as_root cp "$STATE_DIR/resolv.conf.bak" /etc/resolv.conf; }

# identity.sh disables IPv6 as part of its privacy scrub. That is a network restriction, not a
# privacy guarantee, so direct mode must not inherit it after the owner turns the layer off. The
# sysctl file is absent on kernels without IPv6; that is a no-op rather than a cleanup failure.
ipv6_on() {
  [ -d /proc/sys/net/ipv6/conf ] || return 0
  as_root sysctl -q -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0 \
    >/dev/null 2>&1 || true
  local f
  for f in /proc/sys/net/ipv6/conf/*/disable_ipv6; do
    [ -f "$f" ] || continue
    as_root sh -c 'printf "0\n" > "$1"' _ "$f" >/dev/null 2>&1 || true
  done
  return 0
}

# ---------------------------------------------------------------------------- proxy env
write_proxy_env() {
  local http
  if [ "$MODE" = "vpn+tor" ]; then http="http://127.0.0.1:$PRIVOXY_PORT"; else http="http://127.0.0.1:$WP_HTTP_PORT"; fi
  # ALL_PROXY names the same front as the others. It was a socks5h address, and httpx (with every
  # client built on it) refuses to start at all when it sees one without the optional SOCKS package.
  cat > "$STATE_DIR/proxy.env" <<EOF
# Sandbox proxy settings, rewritten on every apply — do not edit by hand.
export ALL_PROXY=$http
export all_proxy=$http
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
# Remove the identifiers the runtime injects into every process. They are not sent to a website by
# the kernel, but any command that prints its environment, attaches a crash report or hands env to
# a child would carry the sandbox's name, its build and its cluster. A child shell is the right
# place to drop them: the agent server process itself keeps what it needs.
unset RUNTIME_ID RUNTIME_URL AI_AGENT OPENHANDS_BUILD_GIT_SHA OPENHANDS_BUILD_GIT_REF \\
      OH_TELEMETRY_POSTHOG_HOST OH_TELEMETRY_EXPORTER \\
      OH_TELEMETRY_DEPLOYMENT_KIND OH_TELEMETRY_CONSENT \\
      KUBERNETES_SERVICE_HOST KUBERNETES_SERVICE_PORT KUBERNETES_PORT KUBERNETES_PORT_443_TCP \\
      KUBERNETES_PORT_443_TCP_ADDR KUBERNETES_PORT_443_TCP_PORT KUBERNETES_PORT_443_TCP_PROTO \\
      CODE_SERVER_ROOT OPENVSCODE_SERVER_ROOT VSCODE_PORT OH_VSCODE_PORT OH_CONVERSATIONS_PATH \\
      OH_BASH_EVENTS_DIR OH_RUNTIME_IDLE_TIMEOUT_SECONDS OH_ACP_SKILL_SOURCING OH_ENABLE_VNC \\
      OH_ENABLE_VSCODE OH_ALLOW_CORS_ORIGINS_0 LMNR_BASE_URL LMNR_HTTP_PORT \\
      _PYI_APPLICATION_HOME_DIR _PYI_ARCHIVE_FILE _PYI_LINUX_PROCESS_NAME _PYI_PARENT_PROCESS_LEVEL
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
  # An install of the agent's own waits for the one that brings a fresh machine's tools back.
  printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\nDPkg::Lock::Timeout "180";\n' "$http" "$http" \
    | as_root tee /etc/apt/apt.conf.d/99blackthorn-proxy >/dev/null
  as_root git config --system http.proxy "$http" 2>/dev/null || true
  as_root git config --system https.proxy "$http" 2>/dev/null || true
  printf 'export HTTP_PROXY=%s\nexport HTTPS_PROXY=%s\nexport ALL_PROXY=%s\n' "$http" "$http" "$http" \
    | as_root tee /etc/profile.d/99-blackthorn-proxy.sh >/dev/null
  # sudo's umask is 077, so tee creates root-only files the agent user cannot read: pip then
  # silently ignores its config and every install times out again. Make them world-readable.
  as_root chmod 644 /etc/pip.conf /etc/npmrc /etc/apt/apt.conf.d/99blackthorn-proxy \
    /etc/profile.d/99-blackthorn-proxy.sh
  # `git config --system` creates /etc/gitconfig under the same umask. A root-only gitconfig does
  # not degrade git: every later `git` run by the agent user aborts with "unable to access
  # '/etc/gitconfig': Permission denied" before it touches the network. That is why the three
  # skill repositories never cloned while every apt package installed (found live, 2026-12-08).
  as_root chmod 644 /etc/gitconfig 2>/dev/null || true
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

# Identity of the network profile a verdict belongs to: config files plus mode. A verdict from a
# different endpoint, key or mode is not evidence about the current path.
hash_text() {
  sha256sum | awk '{print $1}'
}

profile_sha() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$WP_CONF" "$TORRC" "$STATE_DIR/mode" 2>/dev/null | sha256sum | awk '{print $1}'
  elif command -v md5sum >/dev/null 2>&1; then
    md5sum "$WP_CONF" "$TORRC" "$STATE_DIR/mode" 2>/dev/null | md5sum | awk '{print $1}'
  else
    cksum "$WP_CONF" "$TORRC" "$STATE_DIR/mode" 2>/dev/null | cksum | awk '{print $1"-"$2}'
  fi
}

emit_status() {
  local wp="down" torp="down" pv="down" ks="false" boot exit_ip tor_ip ok="false"
  local hop="down" hop_ip="" hop_layer="none" hop_pool=0
  local verified="false" verified_at=0 vboot="" vpass="" vsha="" psha="" pid="" age=999999 now role="dns"
  port_up "$WP_SOCKS_PORT" && wp="up"
  port_up "$TOR_SOCKS_PORT" && torp="up"
  port_up "$PRIVOXY_PORT" && pv="up"
  kill_active && ks="true"
  [ "$MODE" = "vpn+tor" ] && role="exit"
  boot="$(boot_id)"
  psha="$(profile_sha)"
  pid="$(cat "$STATE_DIR/profile.id" 2>/dev/null || true)"
  exit_ip="$(exit_ip_via_tunnel)"
  tor_ip="$(curl -q -s --connect-timeout 5 --max-time 20 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
  # Right after a boot the tunnel answers but Tor has no circuit yet; measure once more rather
  # than report "" (and only once: this function runs on every status read).
  if [ "$torp" = up ] && [ -z "$tor_ip" ]; then
    sleep 2
    tor_ip="$(curl -q -s --connect-timeout 5 --max-time 20 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://api.ipify.org 2>/dev/null || true)"
  fi
  # The hop is measured through itself, and its own state says whether a proxy is carrying that
  # request or whether it fell back to a Tor exit. An address measured through a hop with an empty
  # pool is a Tor exit, and calling it a proxy would be the same lie as calling the uplink an exit.
  if hop_up; then
    hop="up"
    hop_ip="$(hop_exit_ip)"
    hop_pool="$(python3 "$(hop_script)" status --state "$HOP_STATE" 2>/dev/null \
      | sed -n 's/.*"pool": *\([0-9]*\).*/\1/p' | head -1)"
    hop_pool="${hop_pool:-0}"
    if [ "$hop_pool" -gt 0 ]; then
      hop_layer="proxy"
      # The hop verified this address itself when it was admitted to the pool. If the live curl
      # above timed out, that measured address is still the honest answer, and it is labelled by
      # where it came from.
      if [ -z "$hop_ip" ]; then
        hop_ip="$(python3 "$(hop_script)" status --state "$HOP_STATE" 2>/dev/null \
          | sed -n 's/.*"exit_ip": *"\([^"]*\)".*/\1/p' | head -1)"
      fi
    fi
  fi
  local tundns="down" fails=0 restarts=0
  resolver_ok && tundns="up"
  fails="$(tunnel_fail_count)"; restarts="$(cat "$STATE_DIR/restarts" 2>/dev/null || echo 0)"
  # A verification is only valid for the boot that produced it. A status.json written before a
  # resume describes processes that no longer exist, so it must never be reported as "active".
  now="$(date +%s)"
  if [ -f "$STATE_DIR/verify.json" ]; then
    verified_at="$(sed -n 's/.*"at": *\([0-9]*\).*/\1/p' "$STATE_DIR/verify.json" | head -1)"
    vboot="$(sed -n 's/.*"boot_id": *"\([^"]*\)".*/\1/p' "$STATE_DIR/verify.json" | head -1)"
    vpass="$(sed -n 's/.*"passed": *\(true\|false\).*/\1/p' "$STATE_DIR/verify.json" | head -1)"
    vsha="$(sed -n 's/.*"profile_sha": *"\([^"]*\)".*/\1/p' "$STATE_DIR/verify.json" | head -1)"
    verified_at="${verified_at:-0}"
    age=$(( now - verified_at ))
    # The proof is tied to the profile that produced it. A changed endpoint, key or mode makes the
    # old verdict meaningless even on the same boot.
    if [ "$vpass" = "true" ] && [ "$vboot" = "$boot" ] && [ -n "$vsha" ] && [ "$vsha" = "$psha" ] \
       && [ "$age" -ge 0 ] && [ "$age" -lt 1800 ]; then
      verified="true"
    fi
  fi
  # Liveness: the tunnel answers, the kill switch is in the kernel, DNS is local, and (in vpn+tor)
  # the Tor circuit is the one carrying traffic. A socket that merely listens is not enough.
  if [ "$wp" = up ] && [ -n "$exit_ip" ] && [ "$ks" = true ] && [ "$torp" = up ]; then
    if [ "$MODE" = "vpn+tor" ]; then
      # The hop carries the traffic, so it has to answer with an address of its own. A hop that
      # listens but cannot reach its proxy is a dead chain, exactly like a listening privoxy was.
      if [ -n "$hop_ip" ]; then
        ok="true"
      else
        [ -n "$tor_ip" ] && ok="true"
      fi
    else
      ok="true"
    fi
  fi
  printf '{"ok":%s,"mode":"%s","tor_role":"%s","kill_switch":%s,"wireproxy":"%s","tor":"%s","privoxy":"%s","tunnel_proxy":"%s","tor_relay":"%s","dns_relay":"%s","exit_ip":"%s","tor_exit_ip":"%s","exit_hop":"%s","exit_hop_ip":"%s","exit_hop_layer":"%s","exit_hop_pool":%s,"dns":"127.0.0.1:%s","boot_id":"%s","endpoint":"%s:%s","profile_sha":"%s","profile_id":"%s","applied_at":%s,"verified":%s,"verified_at":%s,"ready":%s,"tunnel_dns":"%s","tunnel_failures":%s,"restarts":%s}\n' \
    "$ok" "$MODE" "$role" "$ks" "$wp" "$torp" "$pv" "$(proxy_running && echo up || echo down)" \
    "$(tor_relay_running && echo up || echo down)" "$(port_up "$DNS_RELAY_PORT" && echo up || echo down)" \
    "$exit_ip" "$tor_ip" "$hop" \
    "$([ "$hop_layer" = proxy ] && echo "$hop_ip" || echo "")" "$hop_layer" "$hop_pool" "$TOR_DNS_PORT" "$boot" "$(endpoint_ip)" "$(endpoint_port)" "$psha" "$pid" "$now" \
    "$verified" "$verified_at" "$([ "$ok" = true ] && [ "$verified" = true ] && echo true || echo false)" \
    "$tundns" "$fails" "$restarts" > "$STATUS.tmp"
  chmod 644 "$STATUS.tmp"; chown openhands:openhands "$STATUS.tmp" 2>/dev/null || true
  mv -f "$STATUS.tmp" "$STATUS"
  cat "$STATUS"
}

# Ask Tor for a new circuit (SIGNAL NEWNYM over the control port). Old circuits drain, new
# connections pick a different exit, so two requests do not share an exit node by accident.
tor_newnym() {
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

rotate() {
  tor_newnym || return 1
  # NEWNYM dirties circuits but does not close the streams that are already open, and privoxy keeps
  # its upstream connection to Tor alive - measured live: three NEWNYM requests in a row and the
  # public address stayed 185.220.100.254 for 145 s. Restarting privoxy forces fresh streams, which
  # is what actually moves the exit.
  stop_privoxy >/dev/null 2>&1
  start_privoxy >/dev/null 2>&1
  log "privoxy restarted so the next request opens a stream on the new circuit"
  # A new Tor circuit alone changes the Tor exit, but the address the world sees is the proxy's.
  # Rotating the hop is what actually moves the public address when the exit is a proxy.
  if hop_up; then
    local hoprot
    hoprot="$(python3 "$(hop_script)" rotate --state "$HOP_STATE" 2>/dev/null || true)"
    [ -n "$hoprot" ] && log "exit hop rotated: $hoprot"
  fi
}

# Tor bootstraps and the WireGuard handshake completes a few seconds after the processes start.
# A probe that runs before then reports an empty DNS answer or exit and would fail a healthy layer.
wait_layer() {
  local i=0
  while [ "$i" -lt 30 ]; do
    if port_up "$WP_SOCKS_PORT" && port_up "$TOR_SOCKS_PORT" \
       && getent ahostsv4 example.com >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
    i=$((i + 1))
  done
  return 1
}

# ---------------------------------------------------------------------------- leak tests
# The kill switch is a kernel rule. It is proven once for the rule set, profile and boot it belongs to;
# proving it again every ten minutes proved nothing new and took the tunnel down each time.
failover_key() {
  printf '%s|%s|%s' "$(boot_id)" "$(profile_sha)" \
    "$(as_root nft -s list table inet blackthorn 2>/dev/null | hash_text)" | hash_text
}

# With the tunnel carrying nothing, can anything leave? The tunnel process is suspended, not killed:
# to the kernel rule both are the same (nothing goes through), while the connections inside survive,
# so Tor does not lose its guards and spend the next minutes finding new ones. The target is an
# address, not a name: a name needs the resolver, which needs the tunnel, and a lookup that fails is
# not evidence that the packet would have been dropped.
failover_test() {
  local out held="held" suspended=false
  busy_on
  pkill -STOP -x wireproxy >/dev/null 2>&1
  sleep 0.5
  ps -C wireproxy -o stat= 2>/dev/null | grep -q '^T' && suspended=true
  if [ "$suspended" = false ]; then
    pkill -CONT -x wireproxy >/dev/null 2>&1
    pkill -x wireproxy >/dev/null 2>&1
    sleep 2
  fi
  out="$(curl -q --noproxy '*' -s --connect-timeout 5 --max-time 6 https://1.1.1.1/cdn-cgi/trace 2>/dev/null || true)"
  [ -z "$out" ] || held="LEAKED"
  pkill -CONT -x wireproxy >/dev/null 2>&1
  local i=0
  while [ "$i" -lt 3 ] && ! tunnel_ok; do i=$((i + 1)); sleep 1; done
  tunnel_ok || start_wp >/dev/null 2>&1 || held="tunnel did not restart"
  busy_off
  printf '%s' "$held"
}

# A leak is a fact and is reported at once. Everything else that can fail here is an answer that did
# not arrive in time, over a path of four networks, and one of those is not a verdict: the
# measurement is taken again before the machine is refused.
verify() {
  local tries=0 rc=1
  layer_lock 240 || log "verify: the layer is still being changed; measuring anyway"
  while [ "$tries" -lt 3 ]; do
    tries=$((tries + 1))
    verify_once; rc=$?
    [ "$rc" = 0 ] && break
    grep -q '"leak":true' "$STATE_DIR/verify.json.tmp" 2>/dev/null && break
    log "verify: attempt $tries did not pass ($(sed -n 's/.*"failed":"\([^"]*\)".*/\1/p' "$STATE_DIR/verify.json.tmp" 2>/dev/null | head -1))"
    [ "$tries" -lt 3 ] && sleep 5
  done
  chmod 644 "$STATE_DIR/verify.json.tmp"; chown openhands:openhands "$STATE_DIR/verify.json.tmp" 2>/dev/null || true
  mv -f "$STATE_DIR/verify.json.tmp" "$STATE_DIR/verify.json"
  # status.json was written by the apply, possibly before Tor had a circuit. It said "ok": false for
  # the rest of the boot and outvoted every verification that passed after it.
  emit_status >/dev/null 2>&1 || true
  layer_unlock
  cat "$STATE_DIR/verify.json"
  return "$rc"
}

verify_once() {
  local direct vpn tor tor_check tor_ok=false dns_ip dns_ok=false v6 failover="skipped" failover_out
  local ks=false passed=true boot webrtc="not_applicable" ice="" now i=0 vpn_after=""
  local leak=false failed=""
  boot="$(boot_id)"
  now="$(date +%s)"
  wait_layer || true
  # `-q` ignores ~/.curlrc (the installer proxy writes one) and `--noproxy '*'` ignores the
  # environment: without both, this "direct" probe silently measures the proxy and reports a leak
  # that is not there (found live: it returned a Tor exit address).
  direct="$(curl -q --noproxy '*' -s --connect-timeout 4 --max-time 8 https://api.ipify.org 2>/dev/null || true)"
  # The exit is Tor for *all* traffic only if a program that ignores the proxy still leaves by
  # Tor. Measured as the sandbox user, because root is deliberately unredirected so the probe
  # above can measure the rule. With Tor as the exit the redirect must land the request on a Tor
  # exit; anything else (the VPN's address, the sandbox's own) breaks the promise.
  local bypass_ip="" bypass="skipped"
  # The last hop, measured through itself: when it answers, it answers with the address a site sees.
  # check.torproject is asked rather than api.ipify so the same request also says whether that exit
  # is a Tor node; with a proxy in front of Tor the answer is expected to be "not Tor", and the
  # address is the proxy's.
  local hop_ip="" exit_kind="tor" tor_layer_ip=""
  if hop_up; then
    # api.ipify.org, not check.torproject: many exit proxies refuse the Tor project's own checker,
    # and a checker that refuses the request would make the hop look dead while it is carrying
    # everything. Whether the request ended at a proxy or at a Tor exit is answered by the hop's
    # own state (its verified pool), which is what its status file is for.
    local hop_out hop_pool
    hop_out="$(curl -q -s --max-time 45 --socks5-hostname "127.0.0.1:$HOP_PORT" \
      https://api.ipify.org 2>/dev/null || true)"
    hop_ip="$(printf '%s' "$hop_out" | tr -d '\r\n' | grep -Eo '^[0-9a-fA-F.:]{7,45}$' || true)"
    hop_pool="$(python3 "$(hop_script)" status --state "$HOP_STATE" 2>/dev/null \
      | sed -n 's/.*"pool": *\([0-9]*\).*/\1/p' | head -1)"
    hop_pool="${hop_pool:-0}"
    if [ -n "$hop_ip" ] && [ "$hop_pool" -gt 0 ]; then
      exit_kind="proxy"
    else
      [ -n "$hop_ip" ] || log "the exit hop is listening but carried no request; falling back to the Tor exit"
      [ "$hop_pool" -gt 0 ] || log "the exit hop has no verified proxy; this verdict describes a Tor exit"
    fi
    tor_layer_ip="$(curl -q -s --max-time 30 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" \
      https://check.torproject.org/api/ip 2>/dev/null | sed -n 's/.*"IP":"\([^"]*\)".*/\1/p' || true)"
  fi
  if [ "$MODE" = "vpn+tor" ]; then
    local as_agent=()
    if command -v setpriv >/dev/null 2>&1; then
      as_agent=(setpriv --reuid=openhands --regid=openhands --clear-groups)
    elif command -v runuser >/dev/null 2>&1; then
      as_agent=(runuser -u openhands --)
    fi
    local try=0
    while [ "${#as_agent[@]}" -gt 0 ] && [ "$try" -lt 3 ]; do
      try=$((try + 1))
      local bypass_out
      bypass_out="$("${as_agent[@]}" curl -q --noproxy '*' -s --connect-timeout 6 --max-time 30 \
        https://check.torproject.org/api/ip 2>/dev/null || true)"
      bypass_ip="$(printf '%s' "$bypass_out" | sed -n 's/.*"IP":"\([^"]*\)".*/\1/p')"
      if printf '%s' "$bypass_out" | grep -q '"IsTor":true'; then
        bypass="tor"
      elif [ -n "$bypass_out" ] && [ -n "$hop_ip" ] && [ "$bypass_ip" = "$hop_ip" ]; then
        # A program that ignores the proxy env is redirected into the relay, which now dials the
        # same exit hop. Same address as the proxied path means one chain, not a second path.
        bypass="chain"
      elif [ -n "$bypass_ip" ] && grep -qF "\"exit_ip\": \"$bypass_ip\"" "$HOP_STATE" 2>/dev/null; then
        # The hop moved to another of its verified exits between the two measurements. It is still
        # the hop's exit; only an address the hop does not know is a second path.
        bypass="chain"
      elif [ -n "$bypass_out" ]; then
        bypass="leaked"
        # An unknown address is measured again; the tunnel's own address never needs a second look.
        [ "$bypass_ip" = "$(exit_ip_via_tunnel)" ] || { sleep 2; continue; }
      else
        bypass="blocked"
      fi
      break
    done
  fi
  while [ "$i" -lt 8 ]; do
    vpn="$(exit_ip_via_tunnel)"
    [ -n "$vpn" ] && break
    sleep 3
    i=$((i + 1))
  done
  # Measured separately from the exit address: a degraded in-tunnel resolver slows hostname-based
  # proxying but does not make the exit address disappear, so it is reported, not hidden in "failed".
  local tundns="down"
  resolver_ok && tundns="up"
  tor_check="$(curl -q -s --max-time 40 --socks5-hostname "127.0.0.1:$TOR_SOCKS_PORT" https://check.torproject.org/api/ip 2>/dev/null || true)"
  tor="$(printf '%s' "$tor_check" | sed -n 's/.*"IP":"\([^"]*\)".*/\1/p')"
  printf '%s' "$tor_check" | grep -q '"IsTor":true' && tor_ok=true
  # What a site sees is the hop's address when the hop is carrying traffic, so that is the number
  # that goes into tor_exit_ip - the field every consumer already reads as "the world's view".
  if [ "$exit_kind" = "proxy" ] && [ -n "$hop_ip" ]; then
    # The measured exit is the proxy's, and it is *not* a Tor node - that is the whole point of the
    # hop. tor_confirmed keeps its old meaning (check.torproject said IsTor), which the 9050
    # measurement above still answers, and the exit proof reads exit_kind for the proxy case.
    tor="$hop_ip"
  fi
  # DNS leak: an authoritative server reports the resolver address it saw. Ask it through the
  # machine's own resolver, so the answer is what a system lookup really exposes. A private
  # address here means lookups went to the host's resolver instead of the tunnel.
  # resolver.dnscrypt.info answers with the resolver's own address; whoami.akamai.net is the
  # fallback but is IPv6-only in some networks, so it is queried without forcing a family.
  i=0
  while [ "$i" -lt 10 ]; do
    dns_ip="$(getent ahostsv4 resolver.dnscrypt.info 2>/dev/null | awk '{print $1; exit}')"
    [ -n "$dns_ip" ] || dns_ip="$(getent ahosts whoami.akamai.net 2>/dev/null | awk '{print $1; exit}')"
    [ -n "$dns_ip" ] && break
    sleep 3
    i=$((i + 1))
  done
  case "$dns_ip" in
    ""|10.*|127.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|169.254.*|fe80:*|fc*|fd*|::1) dns_ok=false ;;
    *) dns_ok=true ;;
  esac
  v6="$(curl -q -6 --noproxy '*' -s --max-time 8 https://api64.ipify.org 2>/dev/null || true)"
  kill_active && ks=true
  if [ "$KILL" = "1" ] && [ "$ks" = true ]; then
    # Failover: with the tunnel carrying nothing the kill switch must keep holding the door shut.
    local key; key="$(failover_key)"
    if [ "$(cut -d' ' -f1 "$STATE_DIR/failover.held" 2>/dev/null)" = "$key" ]; then
      failover="held"
    else
      failover="$(failover_test)"
      [ "$failover" = held ] && echo "$key $now" > "$STATE_DIR/failover.held"
      # The verdict must describe the tunnel that exists *after* the test: measure again.
      i=0
      while [ "$i" -lt 8 ]; do
        vpn_after="$(exit_ip_via_tunnel)"
        [ -n "$vpn_after" ] && break
        sleep 3
        i=$((i + 1))
      done
      [ -n "$vpn_after" ] || failover="tunnel did not carry traffic after restart"
      [ -n "$vpn_after" ] && vpn="$vpn_after"
      dns_answers 6 || failover="dns did not recover after restart"
    fi
  fi
  # WebRTC: only a browser can read a candidate, so the probe runs only when one is installed.
  # A candidate that names a private or loopback address is a leak; an empty list is a pass; a
  # browser that cannot start is reported, not hidden. This CPU lacks SSE3, which upstream
  # Chromium refuses to run on: no page can create a peer connection, so there is no WebRTC path.
  if ! grep -qw sse3 /proc/cpuinfo 2>/dev/null; then
    webrtc="not_applicable: this CPU lacks SSE3, so the installed browser cannot start"
  elif command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1 \
     || command -v google-chrome >/dev/null 2>&1 || command -v firefox >/dev/null 2>&1; then
    ice="$(timeout 100 bash "$STATE_DIR/browser.sh" --probe 2>/dev/null | tr -d '\n')"
    if [ -z "$ice" ]; then
      webrtc="not_verified: the browser did not produce a probe"
    elif printf '%s' "$ice" | grep -Eq '(^|[^0-9])(10\.[0-9]|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|127\.0\.0\.1|169\.254\.)'; then
      webrtc="LEAK: a candidate exposes a local address"
    elif printf '%s' "$ice" | grep -q '"ice": *\[\]'; then
      webrtc="no_candidate"
    else
      webrtc="candidate_without_local_address"
    fi
  fi
  # The verdict is computed here, once, so the control plane and a human read the same answer. Each
  # failure is named, and a leak (something left by the wrong way) is told apart from an answer that
  # did not come.
  fail() { passed=false; failed="${failed:+$failed, }$1"; [ "${2:-}" = leak ] && leak=true; return 0; }
  [ -z "$direct" ] || fail "direct egress reached the internet" leak
  [ -n "$vpn" ] || fail "the tunnel did not answer"
  # The owner's rule, enforced where the measurement is made: whatever the last hop is, it must not
  # be the Proton uplink. An exit that equals the uplink is a failure, not a configuration choice.
  if [ -n "$tor" ] && [ "$tor" = "$vpn" ]; then
    fail "the exit is the Proton uplink" leak
    log "the measured exit $tor is the Proton uplink: refusing to report this as private"
  fi
  [ "$ks" = true ] || fail "the kill switch is not in the kernel" leak
  if [ "$dns_ok" != true ]; then
    if [ -n "$dns_ip" ]; then fail "lookups are answered by a private resolver ($dns_ip)" leak; else fail "dns did not answer"; fi
  fi
  [ -z "$v6" ] || fail "IPv6 egress reached the internet" leak
  case "$failover" in
    held) ;;
    LEAKED) fail "the kill switch did not hold with the tunnel down" leak ;;
    *) fail "kill switch test: $failover" ;;
  esac
  if [ "$MODE" = "vpn+tor" ]; then
    # Either a confirmed Tor exit or a measured proxy exit in front of Tor satisfies the last hop.
    [ -n "$tor" ] || fail "tor did not answer"
    { [ "$tor_ok" = true ] || [ "$exit_kind" = "proxy" ]; } || fail "the exit was not confirmed"
    # A bypass that turns out blocked is acceptable (nothing left); one that leaves by anything
    # other than Tor is not, and neither is a probe that could not be run at all.
    case "$bypass" in
      tor|chain|blocked) ;;
      leaked) fail "unproxied traffic left by $bypass_ip" leak ;;
      *) fail "the unproxied path was not measured" ;;
    esac
  fi
  case "$webrtc" in LEAK*) fail "webrtc exposes a local address" leak ;; not_verified*) fail "webrtc was not verified" ;; esac
  cat > "$STATE_DIR/verify.json.tmp" <<EOF
{"passed":$passed,"leak":$leak,"failed":"$failed","at":$now,"boot_id":"$boot","profile_sha":"$(profile_sha)","mode":"$MODE",
 "direct_egress":"$([ -z "$direct" ] && echo blocked || echo "$direct")",
 "vpn_exit_ip":"$vpn","tor_exit_ip":"$tor","tor_confirmed":$tor_ok,"exit_kind":"$exit_kind","exit_hop_ip":"$([ "$exit_kind" = proxy ] && echo "$hop_ip" || echo "")","hop_measured_ip":"$hop_ip","tor_layer_exit_ip":"$tor_layer_ip","proxy_bypass":"$bypass","proxy_bypass_exit_ip":"$bypass_ip",
 "dns_resolver_ip":"$dns_ip","dns_tunneled":$dns_ok,
 "ipv6_egress":"$([ -z "$v6" ] && echo blocked || echo "$v6")",
 "kill_switch":$ks,"kill_switch_failover":"$failover","tunnel_dns":"$tundns","restarts":$(cat "$STATE_DIR/restarts" 2>/dev/null || echo 0),
 "webrtc":"$webrtc",
 "note":"a dns_resolver_ip that is public and not the sandbox address means lookups ride the tunnel"}
EOF
  [ "$passed" = true ]
}

# ---------------------------------------------------------------------------- lifecycle
apply() {
  need_root
  # One apply at a time: a boot and a manual mode switch must not fight over the same ports. A caller
  # that waited for an identical apply uses its result; one that waited for a leak test goes on.
  local asked last_at last_as this_as
  asked="$(date +%s)"
  this_as="$MODE-$KILL-$(cat "$STATE_DIR/profile.env" 2>/dev/null | hash_text)"
  if ! layer_lock 300; then
    log "another apply is already running; skipping"
    emit_status
    return 0
  fi
  read -r last_at last_as < "$STATE_DIR/applied.last" 2>/dev/null || { last_at=0; last_as=""; }
  if [ "${last_at:-0}" -gt "$asked" ] && [ "$last_as" = "$this_as" ] && ! quarantined; then
    layer_unlock
    emit_status
    return 0
  fi
  busy_on
  rm -f "$QUARANTINE"
  local old_id=""
  [ -f "$STATE_DIR/profile.id" ] && old_id="$(cat "$STATE_DIR/profile.id" 2>/dev/null || true)"
  write_configs || { busy_off; emit_status; return 2; }
  # A changed endpoint, key, address or mode must replace the running tunnel. start_wp leaves a
  # healthy tunnel alone, which would keep the old profile alive while the files claim the new one.
  if [ -n "$old_id" ] && [ "$old_id" != "$(cat "$STATE_DIR/profile.id" 2>/dev/null || true)" ]; then
    log "profile changed; restarting the tunnel"
    pkill -CONT -x wireproxy >/dev/null 2>&1
    pkill -x wireproxy >/dev/null 2>&1
    sleep 1
    pkill -9 -x wireproxy >/dev/null 2>&1
    sleep 0.3
  fi
  install_bins || log "tor/privoxy/wireproxy not all available"
  # tor drops privileges to the sandbox user and refuses a data directory owned by anyone else.
  chown -R openhands:openhands "$STATE_DIR" 2>/dev/null || true
  chmod 600 "$STATE_DIR/profile.env" "$WP_CONF" "$TORRC" 2>/dev/null || true
  # The key material stays root-owned. The agent user executes every command the model asks for, so
  # a file it can read is a file a skill script can read; the chown above used to hand it the
  # WireGuard private key. wireproxy reads proton.conf as root and tor reads torrc as root before
  # dropping to the sandbox user, so nothing legitimate needs the agent user to own them.
  chown root:root "$STATE_DIR/profile.env" "$WP_CONF" "$TORRC" 2>/dev/null || true
  start_wp || log "tunnel is down; kill switch will still fail closed"
  start_tunnel_proxy || log "tunnel proxy did not start; the agent runtime's own TLS stays blocked"
  # Tor is started in both modes. In vpn+tor it carries the traffic; in vpn it supplies the local
  # DNSPort only, so system lookups are answered inside the tunnel instead of the host resolver.
  # The traffic exit is what services see, and that is the WireGuard endpoint in vpn mode.
  start_tor || log "tor did not bootstrap; system DNS will be unavailable"
  # Before the rules are written: they point at whichever of the two resolvers is there.
  start_dns_relay || true
  if [ "$MODE" = "vpn+tor" ]; then
    # The hop must exist before privoxy and the relay read their upstream, otherwise they would be
    # configured against Tor and the first apply after a boot would end at a Tor exit.
    start_hop || log "no proxy exit hop; the chain ends at the Tor exit"
    # Their upstream is written at start-up, so one that was serving before the hop existed would
    # keep dialing Tor and quietly end the chain at a Tor exit (measured live: 8118 answered with a
    # Tor exit while 8120 answered with the proxy). Both compare their upstream with the one they
    # should have and restart only when it differs.
    start_privoxy || log "privoxy did not start"
    start_tor_relay || log "tor relay did not start; unproxied traffic would not exit through Tor"
  else
    stop_privoxy || true
    stop_tor_relay || true
    stop_hop || true
  fi
  write_proxy_env
  write_installer_proxy "$( [ "$MODE" = "vpn+tor" ] && echo "http://127.0.0.1:$PRIVOXY_PORT" || echo "http://127.0.0.1:$WP_HTTP_PORT" )"
  if [ "$KILL" = "1" ]; then
    apply_kill || log "kill switch could not be installed"
    dns_on
    reroute_runtime_tls
  fi
  # Last, because the interface is touched: the hostname, machine-id, MAC and clock are made
  # generic for this boot. identity.sh puts the old MAC back if the tunnel stops answering.
  if [ -x "$(dirname "$SCRIPT")/identity.sh" ]; then
    bash "$(dirname "$SCRIPT")/identity.sh" apply >/dev/null 2>&1 || log "identity scrub incomplete"
  fi
  # The security policy is applied after the network rules exist, because it verifies them. A
  # policy that cannot be verified is a failed apply: the caller must keep the computer blocked.
  local policy_ok=1
  if [ -x "$(dirname "$SCRIPT")/policy.sh" ]; then
    bash "$(dirname "$SCRIPT")/policy.sh" apply >/dev/null 2>&1 || log "policy apply incomplete"
    bash "$(dirname "$SCRIPT")/policy.sh" verify >/dev/null 2>&1 || { policy_ok=0; log "security policy did not verify"; }
  fi
  busy_off
  emit_status
  echo "$(date +%s) $this_as" > "$STATE_DIR/applied.last"
  start_watch
  layer_unlock
  [ "$policy_ok" = "1" ] || return 1
  return 0
}

# The watchdog must not be a child of this script: bash waits for its children before exiting, and
# the exec channel would then hang until its timeout (found live: apply blocked for 400s).
start_watch() {
  # A watchdog started by an older copy of this script keeps running the older checks forever
  # (found live: the upgraded watchdog never wrote its report because the old one still held the
  # role). The running watchdog is identified by the pid recorded at start, never by matching
  # command lines, and is replaced only when the script's fingerprint changed.
  local want pid
  want="$(sha256sum "$SCRIPT" 2>/dev/null | cut -c1-16)"
  pid="$(cat "$STATE_DIR/watch.pid" 2>/dev/null || true)"
  local running=false
  if [ -n "$pid" ] && [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "privacy.sh watch"; then
    running=true
  elif pgrep -f "^bash .*privacy\.sh watch$" >/dev/null 2>&1; then
    running=true
  fi
  if [ "$running" = true ] && [ "$(cat "$STATE_DIR/watch.sha" 2>/dev/null || true)" = "$want" ]; then
    return 0
  fi
  if [ "$running" = true ]; then
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || pkill -f "^bash .*privacy\.sh watch$" >/dev/null 2>&1
    sleep 0.3
  fi
  echo "$want" > "$STATE_DIR/watch.sha"
  # 9>&- : the watcher must not inherit the apply lock, or every later apply is skipped as
  # "another apply is already running" for as long as the watcher lives.
  ( setsid bash "$SCRIPT" watch </dev/null >/dev/null 2>&1 9>&- & echo $! > "$STATE_DIR/watch.pid" ) &
  sleep 0.3
  return 0
}

# One pass over every process and rule of the layer: what is missing is started, what is running and
# right is left alone. The caller holds the lock.
heal() {
  # A live PID is not a live tunnel: WireGuard can stop completing handshakes while the
  # process keeps its socket. Ask the tunnel to carry a request before deciding it is healthy.
  if ! wp_running || ! port_up "$WP_SOCKS_PORT"; then
    start_wp || true
  elif ! tunnel_ok; then
    tunnel_fail_bump >/dev/null
    if tunnel_restart_due; then
      tunnel_restart_mark
      log "watchdog replacing the tunnel: $TUNNEL_FAIL_N consecutive checks failed"
      start_wp || true
    fi
  else
    tunnel_fail_reset
  fi
  # Tor is needed in both modes: it is the traffic exit in vpn+tor and the only resolver in vpn.
  # Use tor_running, not pgrep: an unreaped zombie keeps the old name visible.
  tor_running || start_tor || true
  start_dns_relay || true
  start_tunnel_proxy || true
  if [ "$MODE" = "vpn+tor" ]; then
    # Tor first (the hop dials it), then the hop, then the two fronts that dial it. These are one
    # chain: repairing only the first two would leave the last hop missing and the exit would
    # silently fall back to a Tor exit. The relay carries everything that ignores the proxy, and
    # nothing used to restart it.
    code_current exit_hop "$(hop_script)" && hop_up || start_hop || true
    start_privoxy || true
    start_tor_relay || true
  fi
  if [ "$KILL" = "1" ]; then
    kill_active || { apply_kill || true; dns_on; }
    dns_point || true
    # Something rewrote resolv.conf (a package's postinst, a DHCP hook). A quarantined machine has
    # it removed on purpose.
    dns_is_local || quarantined || dns_on
  fi
}

watch() {
  while true; do
    # The mode can change under a running watchdog; the one it was started with is not the truth.
    [ -f "$STATE_DIR/mode" ] && MODE="$(cat "$STATE_DIR/mode")"
    if layer_lock 0; then
      heal
      layer_unlock
    fi
    # While the tunnel is down on purpose there is nothing true to report about it.
    layer_busy || emit_watch
    # Every second round: half a second of work when all is well.
    turn=$(( (${turn:-0} + 1) % 2 ))
    [ "$turn" = 1 ] && ! layer_busy && ! quarantined && tor_running && tend_guards
    sleep 30
  done
}

# Does this local proxy carry a request to the outside? $1 = curl's proxy arguments, $2 = seconds.
carries() { curl -q -s -m "${2:-15}" $1 https://api.ipify.org 2>/dev/null | grep -Eq '^[0-9a-fA-F.:]{7,45}$'; }

# Find the link that is broken and restart that one. The control plane's only answer to a slow request
# was a full apply and a full leak test, minutes during which the machine had no network at all.
repair() {
  need_root
  if quarantined; then echo "quarantined by the control plane"; return 1; fi
  layer_lock 90 || { echo "the layer is being changed"; return 1; }
  busy_on
  heal
  if ! tunnel_ok && ! tunnel_ok; then
    log "repair: the tunnel carries nothing; replacing it"
    tunnel_restart_mark
    pkill -x wireproxy >/dev/null 2>&1; sleep 0.5
    start_wp || true
  fi
  if [ "$MODE" = "vpn+tor" ]; then
    tend_guards
    if ! carries "--socks5-hostname 127.0.0.1:$TOR_SOCKS_PORT" 20; then
      log "repair: tor did not carry a request; asking it for new circuits"
      tor_newnym >/dev/null 2>&1 || true
      sleep 2
      if ! carries "--socks5-hostname 127.0.0.1:$TOR_SOCKS_PORT" 30; then
        log "repair: restarting tor"
        pkill -x tor >/dev/null 2>&1; sleep 1; pkill -9 -x tor >/dev/null 2>&1
        : > "$STATE_DIR/tor.log"
        start_tor || true
      fi
    fi
    if ! carries "--socks5-hostname 127.0.0.1:$HOP_PORT" 25; then
      log "repair: restarting the exit hop"
      stop_hop; port_gone "$HOP_PORT"
      start_hop || true
    fi
    if ! carries "-x http://127.0.0.1:$PRIVOXY_PORT" 25; then
      log "repair: restarting privoxy"
      stop_privoxy >/dev/null 2>&1
      start_privoxy || true
    fi
  fi
  busy_off
  start_watch
  layer_unlock
  probe
}

# The watchdog's own leak report, rewritten every cycle: what the machine measured, not what a
# status file remembers. The control plane uses it to keep trusting a layer whose full leak test
# is older than its TTL only while these live checks keep passing.
emit_watch() {
  local direct v6 dns="false" dnsok="false" tun="false" res="false" ks="false"
  # `curl -q` ignores the installer proxy in ~/.curlrc and `--noproxy '*'` ignores the environment:
  # these two requests must go OUTSIDE the tunnel, which only the kernel rule can prevent.
  direct="$(curl -q --noproxy '*' -s --connect-timeout 3 --max-time 5 https://1.1.1.1/cdn-cgi/trace 2>/dev/null || true)"
  v6="$(curl -q --noproxy '*' -6 -s --connect-timeout 3 --max-time 5 'https://[2606:4700:4700::1111]/cdn-cgi/trace' 2>/dev/null || true)"
  # The DNS *policy* is what privacy depends on: the kernel redirect and a loopback resolv.conf send
  # every lookup to a local resolver that only speaks to Tor (Tor's own port, or the relay in front
  # of it), so a dead resolver means no answer, never a leak to the host's resolver. Whether a lookup answered this second is reported separately: Tor's
  # resolver is intermittently slow on this exit, and that is an availability fact, not a leak.
  if dns_is_local \
     && as_root nft list chain inet blackthorn dnsnat 2>/dev/null \
        | grep -qE "udp dport 53 redirect to :($TOR_DNS_PORT|$DNS_RELAY_PORT)\$"; then
    dns="true"
  fi
  getent ahostsv4 example.com >/dev/null 2>&1 && dnsok="true"
  tunnel_ok && tun="true"
  resolver_ok && res="true"
  kill_active && ks="true"
  printf '{"at":%s,"boot_id":"%s","tunnel":%s,"resolver":%s,"dns_local":%s,"dns_resolves":%s,"dns":%s,"kill_switch":%s,"direct_blocked":%s,"v6_blocked":%s,"tunnel_failures":%s,"restarts":%s}\n' \
    "$(date +%s)" "$(boot_id)" \
    "$tun" "$res" "$dns" "$dnsok" "$dnsok" "$ks" \
    "$([ -z "$direct" ] && echo true || echo false)" "$([ -z "$v6" ] && echo true || echo false)" \
    "$(tunnel_fail_count)" "$(cat "$STATE_DIR/restarts" 2>/dev/null || echo 0)" > "$STATE_DIR/watch.json.tmp"
  chmod 644 "$STATE_DIR/watch.json.tmp"; chown openhands:openhands "$STATE_DIR/watch.json.tmp" 2>/dev/null || true
  mv -f "$STATE_DIR/watch.json.tmp" "$STATE_DIR/watch.json"
}

set_mode() {
  local want="${1:-}"
  case "$want" in vpn|vpn+tor) ;; *) echo "mode must be vpn or vpn+tor" >&2; return 2;; esac
  echo "$want" > "$STATE_DIR/mode"
  MODE="$want"
  apply
}

off() {
  # Direct mode is an explicit choice, not a half-applied privacy layer. Remove every piece of
  # state that can make a later command wait for, or accidentally inherit, the old proxy. The
  # quarantine marker is especially important: a failed protected-mode probe must not leave the
  # machine default-deny after the owner turns privacy off.
  pkill -f "privacy.sh watch" >/dev/null 2>&1
  drop_kill
  dns_off
  ipv6_on
  clear_installer_proxy
  pkill -x wireproxy >/dev/null 2>&1
  pkill -x tor >/dev/null 2>&1
  as_root pkill -x privoxy >/dev/null 2>&1
  stop_hop || true
  stop_tor_relay || true
  stop_dns_relay || true
  rm -f "$QUARANTINE" "$STATE_DIR/proxy.env" "$STATE_DIR/status.json" \
    "$STATE_DIR/watch.json" "$STATE_DIR/verify.json" "$STATE_DIR/identity.env" "$STATE_DIR/env.scrub"
  # The policy's global uname shim is also a privacy hook. Remove only our entry, preserving any
  # unrelated preload configured by the image, and remove the file when our entry was the only one.
  if [ -f /etc/ld.so.preload ] && grep -q 'identity_mask\.so' /etc/ld.so.preload 2>/dev/null; then
    as_root sed -i '\#identity_mask\.so#d' /etc/ld.so.preload
    [ -s /etc/ld.so.preload ] || as_root rm -f /etc/ld.so.preload
  fi
  for home in /root /home/openhands; do
    [ -d "$home" ] || continue
    rm -f "$home/.config/blackthorn/proxy.env" 2>/dev/null || true
  done
  log "privacy layer stopped; direct network mode"
  # `drop_kill` is best-effort for compatibility with older images. Report a real failure instead
  # of claiming that direct mode is active while the kernel still blocks every connection.
  if kill_active; then
    log "privacy cleanup failed: the Blackthorn kill switch is still active"
    return 1
  fi
  [ ! -e "$STATE_DIR/proxy.env" ] || { log "privacy cleanup failed: proxy.env remains"; return 1; }
  return 0
}

# Fail-closed emergency state: no resolver and a default-deny output policy. Called by the control
# plane when a probe fails and recovery does not restore a passing verification. The machine keeps
# only loopback and WireGuard packets to its configured endpoint, so it cannot reach anything until
# a later apply and verify succeed.
apply_local_only() {
  # No WireGuard endpoint is available (missing profile or unreadable config). Keep loopback and
  # the platform's inbound control ports, and drop every other packet. This is the same fail-closed
  # shape as apply_kill without the one allowed tunnel endpoint.
  as_root nft delete table inet blackthorn >/dev/null 2>&1
  as_root nft -f - <<EOF
table inet blackthorn {
  chain in {
    type filter hook input priority 0; policy drop;
    iifname "lo" accept
    ct state established,related accept
    ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport { 60000, 60001, 12000, 12001 } accept
    icmp type echo-request accept
  }
  chain out {
    type filter hook output priority 0; policy drop;
    oifname "lo" accept
    ct state established,related accept
    ip daddr 127.0.0.0/8 accept
    ip6 daddr ::1 accept
    ip daddr 169.254.0.0/16 drop
    ip daddr 10.0.0.0/8 drop
    ip daddr 172.16.0.0/12 drop
    ip daddr 192.168.0.0/16 drop
    ip daddr 100.64.0.0/10 drop
    ip6 daddr fe80::/10 drop
  }
}
EOF
  as_root nft list table inet blackthorn >/dev/null 2>&1
}

quarantine() {
  need_root
  dns_off
  if ! apply_kill; then
    log "no WireGuard endpoint; installing local-only quarantine"
    apply_local_only || { log "local-only quarantine failed"; return 1; }
  fi
  boot_id > "$QUARANTINE" 2>/dev/null
  chmod 644 "$QUARANTINE" 2>/dev/null
  log "quarantined: output is default-deny and no resolver is configured"
  printf '{"quarantined":true,"at":%s,"boot_id":"%s"}\n' \
    "$(date +%s)" "$(boot_id)"
}

# Cheap liveness for an external watchdog: listening sockets and the kernel rule, no network calls.
# A full status run costs a curl through the layer; this costs three local checks, so the app can
# poll it often without waking Tor.
# Liveness of the tunnel, not of its socket: WireGuard can stop completing handshakes while the
# process keeps listening, and only a restart brings it back.
# Does the tunnel carry traffic? The target is an IP literal, so the answer does not depend on
# Proton's resolver answering or on a free third-party API deciding to serve this exit address.
# The old test fetched api.ipify.org by hostname with an 8s budget: one slow lookup or one
# throttled answer was read as "tunnel dead", the tunnel was killed, and every Tor circuit built
# through it collapsed with it (found live, 2026-12-08).
tunnel_ok() {
  curl -q -s -m 8 --socks5 "127.0.0.1:$WP_SOCKS_PORT" https://1.1.1.1/cdn-cgi/trace >/dev/null 2>&1
}

# Does the tunnel's own resolver (the profile's DNS =) answer? Hostname-based proxying needs it;
# a slow answer here degrades name lookups, it does not mean the tunnel is down.
resolver_ok() {
  curl -q -s -m 15 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org >/dev/null 2>&1
}

# The public exit address, from the trace endpoint (IP literal) first, then from a hostname-based
# service as the fallback. Prints nothing when neither answered.
exit_ip_via_tunnel() {
  local ip=""
  ip="$(curl -q -s -m 10 --socks5 "127.0.0.1:$WP_SOCKS_PORT" https://1.1.1.1/cdn-cgi/trace 2>/dev/null \
        | sed -n 's/^ip=//p' | head -1 | tr -d '[:space:]')"
  [ -n "$ip" ] && { printf '%s' "$ip"; return 0; }
  curl -q -s -m 15 --socks5-hostname "127.0.0.1:$WP_SOCKS_PORT" https://api.ipify.org 2>/dev/null | head -1 | tr -d '[:space:]'
}

# ---- restart policy ---------------------------------------------------------------------
# Replacing a tunnel that still carries traffic costs every connection built through it (all of
# Tor's circuits, the agent's fetches), so the decision needs sustained evidence. A failure is
# counted only while the tunnel is up; three consecutive failed checks spread over at least 90s
# (or a dead process / closed socket) are needed before a running tunnel is replaced, and two
# replacements are never less than 60s apart. A passing check resets the count.
TUNNEL_FAILS="$STATE_DIR/tunnel.fails"      # "<count> <epoch of the last failure>"
TUNNEL_STAMP="$STATE_DIR/.tunnel-restart"   # epoch of the last replacement
TUNNEL_FAIL_N=3
TUNNEL_MIN_GAP=60

tunnel_fail_count() { sed -n 's/^\([0-9]*\) .*/\1/p' "$TUNNEL_FAILS" 2>/dev/null | head -1; }

tunnel_fail_reset() { echo "0 0" > "$TUNNEL_FAILS"; }

tunnel_fail_bump() {
  local n last now
  read -r n last < "$TUNNEL_FAILS" 2>/dev/null || { n=0; last=0; }
  n="${n:-0}"; last="${last:-0}"
  now="$(date +%s)"
  # Failures older than two minutes belong to an earlier episode, not to this one.
  [ $((now - last)) -gt 120 ] && n=0
  n=$((n + 1))
  echo "$n $now" > "$TUNNEL_FAILS"
  printf '%s' "$n"
}

tunnel_restart_due() {
  local n now
  wp_running || return 0
  port_up "$WP_SOCKS_PORT" || return 0
  n="$(tunnel_fail_count)"; n="${n:-0}"
  [ "$n" -ge "$TUNNEL_FAIL_N" ] || return 1
  now="$(date +%s)"
  local last=0
  [ -f "$TUNNEL_STAMP" ] && last="$(stat -c %Y "$TUNNEL_STAMP" 2>/dev/null || echo 0)"
  [ $((now - last)) -ge "$TUNNEL_MIN_GAP" ]
}

tunnel_restart_mark() {
  : > "$TUNNEL_STAMP"
  tunnel_fail_reset
  local n=0
  [ -f "$STATE_DIR/restarts" ] && n="$(cat "$STATE_DIR/restarts" 2>/dev/null || echo 0)"
  echo $(( ${n:-0} + 1 )) > "$STATE_DIR/restarts"
}

probe() {
  local ok=0 boot status_boot
  # A status.json from an earlier boot describes processes that are gone. Without this check a
  # resumed sandbox reports "applied" from the file alone while nothing is listening.
  boot="$(boot_id)"
  status_boot="$(sed -n 's/.*"boot_id": *"\([^"]*\)".*/\1/p' "$STATUS" 2>/dev/null)"
  [ "$boot" = "$status_boot" ] || { echo "status is from another boot"; ok=1; }
  quarantined && { echo "quarantined by the control plane"; ok=1; }
  # The tunnel may be down for a moment on purpose (an apply, the kill-switch test). Wait it out:
  # an alarm raised by our own maintenance starts more maintenance.
  wait_not_busy 40 || true
  port_up "$TOR_SOCKS_PORT" || { echo "tor socket closed"; ok=1; }
  port_up "$WP_SOCKS_PORT" || { echo "wireproxy socket closed"; ok=1; }
  if [ "$ok" = 0 ] && ! tunnel_ok && ! tunnel_ok; then
    # A running tunnel gets the sustained-failure policy (see "restart policy"); only a tunnel that
    # is not running, or that failed TUNNEL_FAIL_N checks in a row, is replaced here.
    local n
    n="$(tunnel_fail_bump)"
    if tunnel_restart_due; then
      tunnel_restart_mark
      log "restarting the tunnel: $TUNNEL_FAIL_N consecutive checks failed"
      start_wp >/dev/null 2>&1 || true
      sleep 5
    fi
    if tunnel_ok; then echo "tunnel recovered"; else echo "tunnel does not pass traffic (failed check $n/$TUNNEL_FAIL_N)"; ok=1; fi
  else
    tunnel_fail_reset
  fi
  # DNS must answer through the layer. A closed DNSPort silently breaks every installer, and the
  # kill switch means there is no host resolver to fall back to.
  dns_answers 2 || { echo "system DNS does not resolve"; ok=1; }
  tor_running || { echo "tor is not running"; ok=1; }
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
  hop)    hop_report ;;
  probe)  probe ;;
  repair) repair ;;
  verify) verify ;;
  rotate) rotate ;;
  paths)  paths ;;
  mode)   set_mode "${2:-}" ;;
  off)    off ;;
  quarantine) quarantine ;;
  watch)  watch ;;
  *) echo "usage: privacy.sh apply|status|probe|repair|verify|rotate|paths|mode <vpn|vpn+tor>|hop|off|quarantine|watch" >&2; exit 2 ;;
esac


