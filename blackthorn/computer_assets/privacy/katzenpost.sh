#!/usr/bin/env bash
# Katzenpost, evaluated rather than adopted.
#
#   katzenpost.sh probe     what the mixnet can and cannot do here (JSON, includes a live gateway test)
#   katzenpost.sh install   fetch kpclientd from the official release, verify its checksum, install
#   katzenpost.sh start     run kpclientd against the public network, through Tor's SOCKS port
#   katzenpost.sh status    is it running, and did it reach a gateway
#   katzenpost.sh stop      stop it
#
# Katzenpost is a mix network, not a tunnel: applications speak to kpclientd over its own protocol
# and the mixnet carries fixed-size Sphinx packets. It has no SOCKS or HTTP proxy interface, so it
# cannot carry the agent's web traffic. What it does have is an [UpstreamProxy] setting, so its
# gateway connection can ride the existing Tor SOCKS port: measured here, kpclientd reaches the
# namenlos gateway in about five seconds that way, with the kill switch untouched. That makes it a
# metadata-protected *messaging* transport layered on Tor, not a replacement for it.
# Sources: https://github.com/katzenpost/katzenpost (README: "pre-alpha and has not been audited")
# and https://katzenpost.network
set -uo pipefail

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
API="https://api.github.com/repos/katzenpost/katzenpost/releases/latest"

proxy() { set -a; . "$STATE_DIR/proxy.env" 2>/dev/null; set +a; }

# The workspace survives a restart, /usr does not: the binary is unpacked here so the client is
# still installed after the sandbox is replaced.
kp_bin() {
  if [ -x "$STATE_DIR/bin/kpclientd" ]; then echo "$STATE_DIR/bin/kpclientd"; return 0; fi
  command -v kpclientd 2>/dev/null && return 0
  return 1
}

# The asset name carries the version, so it is read from the release rather than guessed.
release_json() { proxy; curl -fsS -m 40 "$API" 2>/dev/null; }

deb_url() {
  release_json | tr ',' '\n' | grep -o 'https://[^"]*kpclientd_[0-9.]*_amd64\.deb' | head -1
}

sums_url() {
  release_json | tr ',' '\n' | grep -o 'https://[^"]*SHA256SUMS' | head -1
}

http_code() {
  proxy
  local code
  code="$(curl -sS -m 40 -o /dev/null -w '%{http_code}' -L "$1" 2>/dev/null)" || true
  case "$code" in ""|000) echo unreachable ;; *) echo "http $code" ;; esac
}

probe() {
  local bin="absent" version="" url sums tag site udp
  local path
  if path="$(kp_bin)"; then bin="present"; version="$("$path" --version 2>&1 | head -1)"; fi
  url="$(deb_url)"
  sums="$(sums_url)"
  tag="$(release_json | tr ',' '\n' | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -1)"
  site="$(http_code https://katzenpost.network)"
  if command -v nft >/dev/null 2>&1 && sudo -n nft list table inet blackthorn 2>/dev/null | grep -q 'policy drop'; then
    udp="blocked by the kill switch (only WireGuard UDP is allowed)"
  else
    udp="not restricted (kill switch is off)"
  fi
  cat <<EOF
{
  "client_daemon": "$bin",
  "gateway_via_tor": "$(gateway_seen && echo "connected: $(sed -n 's/.*Connected to gateway \([^ ]*\).*/\1/p' "$STATE_DIR/kpclientd.log" | head -1)" || echo "not measured (katzenpost.sh start)")",
  "client_version": "$version",
  "latest_release": "${tag:-unknown}",
  "release_deb": "${url:-not found}",
  "release_deb_http": "$([ -n "$url" ] && http_code "$url" || echo not-found)",
  "checksums": "${sums:-not found}",
  "project_site": "$site",
  "public_network": "namenlos",
  "client_apps": ["katzenqt", "hushphone"],
  "general_proxy_interface": false,
  "carries_agent_web_traffic": false,
  "gateway_path": "kpclientd [UpstreamProxy] socks5 -> 127.0.0.1:9050 (Tor); no direct UDP is opened",
  "udp_to_gateway": "$udp",
  "maturity": "pre-alpha, unaudited (project's own words)",
  "role_here": "candidate for metadata-protected messaging only; not a VPN and not a Tor replacement"
}
EOF
}

install_client() {
  local tmp url sums name expected actual
  tmp="$(mktemp -d)"
  proxy
  url="$(deb_url)"
  sums="$(sums_url)"
  [ -n "$url" ] || { echo "no release asset found; nothing was installed" >&2; return 1; }
  name="${url##*/}"
  echo "downloading $name" >&2
  curl -fL -m 300 -o "$tmp/$name" "$url" || { echo "download failed" >&2; rm -rf "$tmp"; return 1; }
  if [ -n "$sums" ] && curl -fL -m 60 -o "$tmp/SHA256SUMS" "$sums"; then
    expected="$(awk -v n="$name" '$2==n{print $1}' "$tmp/SHA256SUMS")"
    actual="$(sha256sum "$tmp/$name" | awk '{print $1}')"
    if [ -n "$expected" ] && [ "$expected" != "$actual" ]; then
      echo "checksum mismatch: refusing to install" >&2
      rm -rf "$tmp"
      return 1
    fi
    [ -n "$expected" ] && echo "checksum ok ($expected)" >&2
  else
    echo "no checksum file; not installing" >&2
    rm -rf "$tmp"
    return 1
  fi
  mkdir -p "$STATE_DIR/bin" "$tmp/x"
  if dpkg-deb -x "$tmp/$name" "$tmp/x" 2>/dev/null && [ -x "$tmp/x/usr/bin/kpclientd" ]; then
    cp "$tmp/x/usr/bin/kpclientd" "$STATE_DIR/bin/kpclientd"
    chmod 755 "$STATE_DIR/bin/kpclientd"
    "$STATE_DIR/bin/kpclientd" --version 2>&1 | head -1
  else
    sudo -n apt-get install -y -q "$tmp/$name" && kpclientd --version 2>&1 | head -1
  fi
  rm -rf "$tmp"
}

# The public network config, with the gateway connection pointed at Tor. Without the upstream
# proxy kpclientd wants UDP to the gateway, which the kill switch drops: that path is not opened.
ensure_config() {
  local base="$STATE_DIR/namenlos.toml" cfg="$STATE_DIR/namenlos-tor.toml"
  if [ ! -s "$base" ]; then
    proxy
    curl -fL -m 120 -o "$base" \
      https://raw.githubusercontent.com/katzenpost/katzenpost/main/docker/client-configs/namenlos.toml \
      || { echo "could not fetch the public network config" >&2; return 1; }
  fi
  sed -e 's/^  Type = "none"/  Type = "socks5"/' \
      -e 's/^  Network = ""/  Network = "tcp"/' \
      -e 's/^  Address = ""/  Address = "127.0.0.1:9050"/' "$base" > "$cfg"
  echo "$cfg"
}

gateway_seen() { grep -q "Connected to gateway" "$STATE_DIR/kpclientd.log" 2>/dev/null; }

start_client() {
  local cfg bin
  bin="$(kp_bin)" || { echo "kpclientd is not installed (katzenpost.sh install)" >&2; return 3; }
  cfg="$(ensure_config)" || return 1
  pgrep -f "kpclientd -c $cfg" >/dev/null 2>&1 && { echo '{"ok":true,"already":"running"}'; return 0; }
  : > "$STATE_DIR/kpclientd.log"
  ( export XDG_RUNTIME_DIR=/tmp/xdg; mkdir -p "$XDG_RUNTIME_DIR/katzenpost"
    setsid "$bin" -c "$cfg" >> "$STATE_DIR/kpclientd.log" 2>&1 < /dev/null 9>&- & )
  sleep 12
  if gateway_seen; then
    echo "{\"ok\":true,\"gateway\":\"$(sed -n 's/.*Connected to gateway \([^ ]*\).*/\1/p' "$STATE_DIR/kpclientd.log" | head -1)\",\"via\":\"tor socks 127.0.0.1:9050\"}"
  else
    echo '{"ok":false,"detail":"started but no gateway yet; see /workspace/privacy/kpclientd.log"}'
  fi
}

status_client() {
  local running=false gateway=""
  pgrep -f "kpclientd -c" >/dev/null 2>&1 && running=true
  gateway="$(sed -n 's/.*Connected to gateway \([^ ]*\).*/\1/p' "$STATE_DIR/kpclientd.log" 2>/dev/null | tail -1)"
  printf '{"running":%s,"gateway":"%s","socket":"%s"}\n' "$running" "$gateway" \
    "$([ -S /tmp/xdg/katzenpost/kpclientd.sock ] && echo present || echo absent)"
}

stop_client() {
  for p in $(ps -eo pid,args | awk '/kpclientd -c/ && $2 !~ /sh$/ {print $1}'); do kill "$p" 2>/dev/null; done
  echo '{"stopped":true}'
}

case "${1:-probe}" in
  probe) probe ;;
  install) install_client ;;
  start) start_client ;;
  status) status_client ;;
  stop) stop_client ;;
  *) echo "usage: katzenpost.sh [probe|install|start|status|stop]" >&2; exit 2 ;;
esac
