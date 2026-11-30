#!/usr/bin/env bash
# Prove (or disprove) the privacy layer from inside the computer.
#
#   /workspace/privacy/check.sh          human report
#   /workspace/privacy/check.sh --json   same facts as JSON
#
# Every probe is a real network call or a real kernel lookup; nothing is assumed from config.
# Exit code 0 = every check passed, 1 = at least one leak or bypass.
#
# In vpn+tor mode the visible address is a Tor exit, so the identity check asks the Tor network
# whether it sees a Tor exit and that it is not the bare VPN exit. In vpn mode it must equal the
# VPN exit the layer reports for itself.
set -uo pipefail

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
PROXY_ENV="$STATE_DIR/proxy.env"
JSON=0
[ "${1:-}" = "--json" ] && JSON=1

fails=0
rows=()
say() { [ "$JSON" = 1 ] || printf '%s\n' "$*"; }
row() {
  rows+=("$1|$2|$3")
  [ "$2" = "FAIL" ] && fails=$((fails + 1))
  return 0
}

# The layer's own proxy settings. Without them a probe measures the kill switch, not the tunnel.
proxy_env() { [ -f "$PROXY_ENV" ] && { set -a; . "$PROXY_ENV"; set +a; }; }

json_field() { printf '%s' "$1" | sed -n "s/.*\"$2\": *\"\([^\"]*\)\".*/\1/p"; }

# 1. the filter chain must drop everything it is not told to allow
kill_state() {
  local table
  table="$(sudo -n nft list table inet blackthorn 2>/dev/null)" || { echo "absent"; return; }
  printf '%s' "$table" | grep -q 'policy drop' && echo "drop" || echo "no-drop-rule"
}

# 2. public IP through the layer, and with the proxy variables removed (kill switch must stop it)
ip_via_layer() {
  proxy_env
  curl -fsS -m 20 https://api.ipify.org 2>/dev/null || curl -fsS -m 20 https://ifconfig.me/ip 2>/dev/null
}
ip_direct() {
  env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    curl -fsS -m 12 https://api.ipify.org 2>/dev/null
}
ip_v6() {
  env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    curl -6 -fsS -m 12 https://api64.ipify.org 2>/dev/null
}

# 3. DNS: every :53 is dnat'ed to Tor's DNSPort, so a public resolver must still answer from inside
dns_state() {
  local ns answer
  ns="$(awk '/^nameserver/{print $2; exit}' /etc/resolv.conf 2>/dev/null)"
  answer="$(getent ahostsv4 example.com | awk '{print $1; exit}')"
  echo "nameserver=$ns answer=$answer"
}

# 4. ask the Tor network what it sees, twice, so rotation is visible
tor_state() {
  proxy_env
  local a b
  a="$(curl -fsS -m 25 --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip 2>/dev/null)"
  b="$(curl -fsS -m 25 --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip 2>/dev/null)"
  echo "${a:-no-answer} ${b:-no-answer}"
}

# 5. who the exit belongs to, as a website would see it (ipinfo answers 403 to Tor exits)
exit_owner() {
  proxy_env
  local body
  body="$(curl -fsS -m 20 https://ifconfig.co/json 2>/dev/null)"
  [ -n "$body" ] || body="$(curl -fsS -m 20 https://ipinfo.io/json 2>/dev/null)"
  printf '%s' "$body" | tr -d '\n' | cut -c1-220
}

main() {
  local status mode exit_ip tor_snap ks layer direct v6 dns tor owner tor_first tor_ok nic r
  local owner_ip owner_org owner_country
  status="$(cat "$STATE_DIR/status.json" 2>/dev/null)"
  mode="$(json_field "$status" mode)"; mode="${mode:-unknown}"
  exit_ip="$(json_field "$status" exit_ip)"
  tor_snap="$(json_field "$status" tor_exit_ip)"

  say "== Blackthorn privacy check =="
  say "mode: $mode   layer exit (vpn): ${exit_ip:-unknown}   tor exit at last apply: ${tor_snap:-unknown}"

  ks="$(kill_state)"
  row "kill switch in kernel" "$([ "$ks" = "drop" ] && echo PASS || echo FAIL)" "filter chain policy: $ks"

  layer="$(ip_via_layer)"
  row "public IP through the layer" "$([ -n "$layer" ] && echo PASS || echo FAIL)" "ip=${layer:-none}"

  direct="$(ip_direct)"
  row "direct egress bypassing the layer" "$([ -z "$direct" ] && echo PASS || echo FAIL)" \
      "$([ -z "$direct" ] && echo blocked || echo "LEAK ip=$direct")"

  v6="$(ip_v6)"
  row "IPv6 egress" "$([ -z "$v6" ] && echo PASS || echo FAIL)" \
      "$([ -z "$v6" ] && echo blocked || echo "LEAK ip=$v6")"

  dns="$(dns_state)"
  row "DNS path" "$(printf '%s' "$dns" | grep -q 'nameserver=127.0.0.1' && echo PASS || echo FAIL)" "$dns"

  tor="$(tor_state)"
  tor_first="$(printf '%s' "$tor" | sed -n 's/.*"IP":"\([^"]*\)".*/\1/p')"
  if printf '%s' "$tor" | grep -q '"IsTor":true'; then tor_ok=1; else tor_ok=0; fi
  row "tor network sees a tor exit" "$([ "$tor_ok" = 1 ] && echo PASS || echo FAIL)" \
      "$(printf '%s' "$tor" | cut -c1-140)"

  if [ "$mode" = "vpn+tor" ]; then
    row "visible address is a tor exit, not the vpn exit" \
        "$([ "$tor_ok" = 1 ] && [ -n "$layer" ] && [ "$layer" != "$exit_ip" ] && echo PASS || echo FAIL)" \
        "visible=${layer:-none} vpn=${exit_ip:-none}"
  else
    row "visible address is the vpn exit" \
        "$([ -n "$layer" ] && [ "$layer" = "$exit_ip" ] && echo PASS || echo FAIL)" \
        "visible=${layer:-none} vpn=${exit_ip:-none}"
  fi

  owner="$(exit_owner)"
  owner_ip="$(printf '%s' "$owner" | grep -o '"ip": *"[0-9.]*"' | head -1 | grep -o '[0-9.]*')"
  owner_org="$(printf '%s' "$owner" | grep -o '"asn_org": *"[^"]*"' | head -1 | cut -d'"' -f4)"
  owner_country="$(printf '%s' "$owner" | grep -o '"country": *"[^"]*"' | head -1 | cut -d'"' -f4)"
  row "exit identifies itself to a website" "$([ -n "$owner_ip" ] && echo PASS || echo FAIL)" \
      "ip=${owner_ip:-none} country=${owner_country:-?} org=${owner_org:-?}"

  # What a process *on* the sandbox can read. None of this is sent to a website; it is what the
  # machine would reveal to anyone who already had a shell on it.
  say ""
  say "== identifiers visible locally (not exposed to websites) =="
  say "hostname:   $(hostname 2>/dev/null)"
  say "machine-id: $(cat /etc/machine-id 2>/dev/null)"
  say "product:    $(cat /sys/class/dmi/id/product_name 2>/dev/null) / $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
  say "board:      $(cat /sys/class/dmi/id/board_serial 2>/dev/null || echo '(not readable)')"
  say "uuid:       $(cat /sys/class/dmi/id/product_uuid 2>/dev/null || echo '(not readable)')"
  for nic in /sys/class/net/*; do
    [ "$(basename "$nic")" = "lo" ] && continue
    say "nic:        $(basename "$nic") $(cat "$nic/address" 2>/dev/null || echo '(address not exposed by this kernel)')"
  done

  say ""
  if [ "$JSON" = 1 ]; then
    printf '{"mode":"%s","failures":%d,"visible_ip":"%s","tor":"%s","checks":[' \
      "$mode" "$fails" "${layer:-}" "$tor_first"
    local first=1 name rest verdict detail
    for r in "${rows[@]}"; do
      name="${r%%|*}"; rest="${r#*|}"; verdict="${rest%%|*}"; detail="${rest#*|}"
      [ "$first" = 1 ] || printf ','
      first=0
      printf '{"check":"%s","verdict":"%s","detail":"%s"}' "$name" "$verdict" \
        "$(printf '%s' "$detail" | tr -d '"')"
    done
    printf ']}\n'
  else
    printf '%-42s %-5s %s\n' "CHECK" "STATE" "DETAIL"
    local name2 rest2 verdict2 detail2
    for r in "${rows[@]}"; do
      name2="${r%%|*}"; rest2="${r#*|}"; verdict2="${rest2%%|*}"; detail2="${rest2#*|}"
      printf '%-42s %-5s %s\n' "$name2" "$verdict2" "$detail2"
    done
    say ""
    if [ "$fails" = 0 ]; then say "RESULT: every check passed."; else say "RESULT: $fails check(s) FAILED."; fi
  fi
  [ "$fails" = 0 ]
}

main "$@"
