#!/usr/bin/env bash
# Katzenpost, evaluated rather than adopted.
#
#   katzenpost.sh probe     what the mixnet can and cannot do here (JSON)
#   katzenpost.sh install   fetch kpclientd from the official release (opt-in, changes nothing)
#
# Katzenpost is a mix network, not a tunnel: applications speak to kpclientd over its own protocol
# and the mixnet carries fixed-size Sphinx packets. It has no SOCKS or HTTP proxy interface, so it
# cannot carry the agent's web traffic, and its client traffic is UDP to a gateway, which the
# kill switch drops by design. Routing general traffic through it would mean opening that UDP path
# and revealing the machine's address to the gateway, which is a downgrade from the Tor chain.
# Sources: https://github.com/katzenpost/katzenpost (README, "pre-alpha and has not been audited")
# and https://katzenpost.network
set -uo pipefail

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
RELEASE_DEB="https://github.com/katzenpost/katzenpost/releases/latest/download/kpclientd_debian-13_amd64.deb"

proxy() { set -a; . "$STATE_DIR/proxy.env" 2>/dev/null; set +a; }

reachable() {
  proxy
  local code
  code="$(curl -sS -m 30 -o /dev/null -w '%{http_code}' -L "$1" 2>/dev/null)" || true
  case "$code" in
    ""|000) echo "unreachable" ;;
    *) echo "http $code" ;;
  esac
}

probe() {
  local bin="absent" version="" deb net site udp
  command -v kpclientd >/dev/null 2>&1 && { bin="present"; version="$(kpclientd --version 2>&1 | head -1)"; }
  deb="$(reachable "$RELEASE_DEB")"
  site="$(reachable https://katzenpost.network)"
  # The kill switch allows UDP only to the WireGuard endpoint, so a mixnet gateway has no path out.
  if command -v nft >/dev/null 2>&1 && sudo -n nft list table inet blackthorn 2>/dev/null | grep -q 'policy drop'; then
    udp="blocked by the kill switch (only WireGuard UDP is allowed)"
  else
    udp="not restricted (kill switch is off)"
  fi
  cat <<EOF
{
  "client_daemon": "$bin",
  "client_version": "$version",
  "release_deb": "$deb",
  "project_site": "$site",
  "public_network": "namenlos",
  "client_apps": ["katzenqt", "hushphone"],
  "general_proxy_interface": false,
  "carries_agent_web_traffic": false,
  "udp_to_gateway": "$udp",
  "maturity": "pre-alpha, unaudited (project's own words)",
  "role_here": "candidate for metadata-protected messaging only; not a VPN and not a Tor replacement"
}
EOF
}

install_client() {
  local tmp
  tmp="$(mktemp -d)"
  proxy
  echo "downloading $RELEASE_DEB" >&2
  if ! curl -fL -m 180 -o "$tmp/kpclientd.deb" "$RELEASE_DEB"; then
    echo "download failed; nothing was installed" >&2
    rm -rf "$tmp"
    return 1
  fi
  if sudo -n apt-get install -y -q "$tmp/kpclientd.deb"; then
    kpclientd --version 2>&1 | head -1
  else
    echo "apt refused the package; nothing was installed" >&2
    rm -rf "$tmp"
    return 1
  fi
  rm -rf "$tmp"
}

case "${1:-probe}" in
  probe) probe ;;
  install) install_client ;;
  *) echo "usage: katzenpost.sh [probe|install]" >&2; exit 2 ;;
esac
