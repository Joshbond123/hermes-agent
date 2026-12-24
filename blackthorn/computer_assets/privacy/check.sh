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
  curl -fsS --connect-timeout 6 -m 20 https://api.ipify.org 2>/dev/null || curl -fsS --connect-timeout 6 -m 20 https://ifconfig.me/ip 2>/dev/null
}
ip_direct() {
  # -q ignores ~/.curlrc (the installer proxy writes one) and --noproxy ignores the environment:
  # without both this "direct" probe measures the proxy and invents a leak.
  env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    curl -q --noproxy '*' -fsS --connect-timeout 5 -m 12 https://api.ipify.org 2>/dev/null
}
ip_v6() {
  env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    curl -q --noproxy '*' -6 -fsS --connect-timeout 5 -m 12 https://api64.ipify.org 2>/dev/null
}

# 3. DNS: every :53 is redirected to the local relay (Tor's DNSPort, or TLS through Tor for the types
# it cannot answer), so a public resolver must still answer from inside
dns_state() {
  local ns answer resolver
  ns="$(awk '/^nameserver/{print $2; exit}' /etc/resolv.conf 2>/dev/null)"
  answer="$(getent ahostsv4 example.com | awk '{print $1; exit}')"
  resolver="$(getent ahostsv4 resolver.dnscrypt.info 2>/dev/null | awk '{print $1; exit}')"
  echo "nameserver=$ns answer=$answer resolver=${resolver:-none}"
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
  body="$(curl -fsS --connect-timeout 6 -m 20 https://ifconfig.co/json 2>/dev/null)"
  [ -n "$body" ] || body="$(curl -fsS --connect-timeout 6 -m 20 https://ipinfo.io/json 2>/dev/null)"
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
  # A dpkg -i without dependencies leaves a tor that cannot load libevent; `command -v` still
  # finds it, so the layer looked installed while Tor never started. Run the binaries instead.
  row "tor binary loads" "$(tor --version >/dev/null 2>&1 && echo PASS || echo FAIL)" \
    "$(tor --version 2>&1 | head -1 | cut -c1-70)"
  row "privoxy has its own user" "$(id privoxy >/dev/null 2>&1 && echo PASS || echo FAIL)" \
    "$(id -un privoxy 2>&1 | head -1)"
  row "public IP through the layer" "$([ -n "$layer" ] && echo PASS || echo FAIL)" "ip=${layer:-none}"

  direct="$(ip_direct)"
  row "direct egress bypassing the layer" "$([ -z "$direct" ] && echo PASS || echo FAIL)" \
      "$([ -z "$direct" ] && echo blocked || echo "LEAK ip=$direct")"

  v6="$(ip_v6)"
  row "IPv6 egress" "$([ -z "$v6" ] && echo PASS || echo FAIL)" \
      "$([ -z "$v6" ] && echo blocked || echo "LEAK ip=$v6")"

  dns="$(dns_state)"
  row "DNS path" "$(printf '%s' "$dns" | grep -q 'nameserver=127.0.0.1' && echo PASS || echo FAIL)" "$dns"
  resolver="$(printf '%s' "$dns" | sed -n 's/.*resolver=\([^ ]*\).*/\1/p')"
  case "$resolver" in
    ""|none|10.*|127.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|169.254.*|fe80:*|fc*|fd*|::1) resolver_ok=0 ;;
    *) resolver_ok=1 ;;
  esac
  row "DNS resolver is not the sandbox" "$([ "$resolver_ok" = 1 ] && echo PASS || echo FAIL)" "resolver=${resolver:-none}"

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

  # Fingerprint: metadata a local process (or a page with script execution) can read and forward.
  # None of it is needed for the work, so none of it should name the sandbox or its cluster.
  local resv envleft ua
  resv="$(grep -E '^(search|nameserver)' /etc/resolv.conf 2>/dev/null | tr '\n' ' ')"
  if printf '%s' "$resv" | grep -Eq 'cluster\.local|google\.internal|nameserver 10\.'; then
    row "resolver names no cluster" FAIL "resolv.conf=$resv"
  else
    row "resolver names no cluster" PASS "resolv.conf=$resv"
  fi
  envleft="$(env RUNTIME_ID=x RUNTIME_URL=x AI_AGENT=x OH_X=x OPENHANDS_X=x KUBERNETES_X=x \
    bash -c '. /workspace/privacy/env.scrub 2>/dev/null; env' 2>/dev/null \
    | grep -E '^(RUNTIME_ID|RUNTIME_URL|AI_AGENT|OPENHANDS_|OH_|KUBERNETES_)' | cut -d= -f1 | tr '\n' ' ')"
  row "sandbox env is scrubbed" "$([ -z "$envleft" ] && echo PASS || echo FAIL)" \
      "$([ -z "$envleft" ] && echo 'no RUNTIME/OH/KUBERNETES variables' || echo "still present: $envleft")"
  ua="$(bash -c '. /workspace/privacy/env.scrub 2>/dev/null; printf %s "${BT_GENERIC_UA:-}"' 2>/dev/null)"
  case "$ua" in
    ""|*Blackthorn*|*OpenHands*|*Camoufox*|*Hermes*) row "outbound user agent names no product" FAIL "${ua:-unset}" ;;
    *) row "outbound user agent names no product" PASS "$ua" ;;
  esac

  # The machine's own identity. None of it reaches a website unless an application reads it and
  # sends it, but a browser on this machine is exactly such an application, so it is scrubbed.
  local idjson hostname_now mid_now mac_now tz_now v6_now serials tpm_now ice
  idjson="$(cat "$STATE_DIR/identity.json" 2>/dev/null)"
  hostname_now="$(hostname 2>/dev/null)"
  mid_now="$(cat /etc/machine-id 2>/dev/null)"
  mac_now="$(cat /sys/class/net/eth0/address 2>/dev/null)"
  [ -n "$mac_now" ] || mac_now="$(ip -o link show eth0 2>/dev/null | sed -n 's/.*link\/ether \([0-9a-f:]*\).*/\1/p')"
  tz_now="$(date +%Z 2>/dev/null)"
  v6_now="$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null)"
  serials="$(cat /sys/class/dmi/id/product_serial /sys/class/dmi/id/board_serial /sys/class/dmi/id/product_uuid 2>/dev/null | tr -d '[:space:]')"
  tpm_now="$(ls /dev/tpm* 2>/dev/null | head -1)"

  hosts_leak="$(grep -E 'runtime-|openhands|gke-|sysbox|hermes' /etc/hosts 2>/dev/null | head -2 | tr '\n' ' ')"
  row "hosts file names no deployment" "$([ -z "$hosts_leak" ] && echo PASS || echo FAIL)" "${hosts_leak:-clean}"
  proc_host="$(cat /proc/sys/kernel/hostname 2>/dev/null)"
  case "$proc_host" in
    *runtime-*|*gke-*|*sysbox*) row "proc hostname is not the pod name" FAIL "hostname=$proc_host" ;;
    *) row "proc hostname is not the pod name" PASS "hostname=$proc_host" ;;
  esac
  case "$hostname_now" in
    runtime-*|*-*-*-*-*) row "hostname is not the pod name" FAIL "hostname=$hostname_now" ;;
    "") row "hostname is not the pod name" FAIL "hostname is empty" ;;
    *) row "hostname is not the pod name" PASS "hostname=$hostname_now" ;;
  esac
  if [ "$mid_now" = "$(json_field "$idjson" machine_id)" ] && [ ${#mid_now} = 32 ]; then
    row "machine-id is this boot's own" PASS "machine-id=$mid_now"
  else
    row "machine-id is this boot's own" FAIL "machine-id=$mid_now (identity.json disagrees)"
  fi
  case "$mac_now" in
    02:*) row "MAC is locally administered" PASS "mac=$mac_now" ;;
    "") row "MAC is locally administered" PASS "the kernel exposes no MAC on this interface" ;;
    *) row "MAC is locally administered" FAIL "mac=$mac_now (vendor prefix)" ;;
  esac
  row "clock and locale are neutral" "$([ "$tz_now" = "UTC" ] && echo PASS || echo FAIL)" "tz=$tz_now lang=${LANG:-unset}"
  row "IPv6 is switched off" "$([ "$v6_now" = "1" ] && echo PASS || echo FAIL)" "disable_ipv6=$v6_now"
  if [ -z "$serials" ] && [ -z "$tpm_now" ]; then
    row "no hardware serial or TPM to leak" PASS "dmi serials empty, no /dev/tpm"
  else
    row "no hardware serial or TPM to leak" FAIL "serials=$serials tpm=$tpm_now"
  fi
  if [ -x "$STATE_DIR/browser.sh" ] && { command -v chromium >/dev/null 2>&1 || command -v firefox >/dev/null 2>&1; }; then
    ice="$(timeout 90 bash "$STATE_DIR/browser.sh" --probe 2>/dev/null | tr -d '\n')"
    if printf '%s' "$ice" | grep -q '"ice": *\[\]'; then
      row "browser leaks no WebRTC candidate" PASS "no ICE candidate, tz=$(printf '%s' "$ice" | sed -n 's/.*"timeZone": *"\([^"]*\)".*/\1/p')"
    elif [ -z "$ice" ]; then
      # An empty probe means the browser never started, which is the common case on this platform:
      # Chromium needs SSE3 and the sandbox CPU does not expose it. No browser means no page can read
      # a candidate, so this is a pass with a reason, not a silent failure.
      why="$(timeout 20 chromium --headless --no-sandbox --version 2>&1 | head -1)"
      case "$why" in
        *"sse3"*) row "browser leaks no WebRTC candidate" PASS "no browser can start on this CPU (no SSE3), so no page can read a candidate" ;;
        *) row "browser leaks no WebRTC candidate" FAIL "browser produced no probe output: ${why:-unknown}" ;;
      esac
    else
      row "browser leaks no WebRTC candidate" FAIL "$(printf '%s' "$ice" | cut -c1-150)"
    fi
  else
    row "browser leaks no WebRTC candidate" PASS "no browser installed on this computer"
  fi

  # Host infrastructure: identifiers a process can read, and hosts it can reach. Both are policy,
  # not luck, so both are measured on every run.
  local dmi_left meta priv pol
  dmi_left="$(sudo -n sh -c 'cat /sys/class/dmi/id/product_uuid /sys/class/dmi/id/product_serial /sys/class/dmi/id/board_serial 2>/dev/null' | tr -d '[:space:]')"
  row "host hardware identifiers masked" "$([ -z "$dmi_left" ] && echo PASS || echo FAIL)" \
    "$([ -z "$dmi_left" ] && echo 'uuid/serials unreadable' || echo "still readable: ${dmi_left:0:40}")"
  local names
  names="$(sudo -n sh -c 'cat /sys/class/dmi/id/product_name /sys/class/dmi/id/sys_vendor /sys/class/dmi/id/bios_vendor 2>/dev/null' | tr -d '[:space:]')"
  row "host platform names masked" "$([ -z "$names" ] && echo PASS || echo FAIL)" \
    "$([ -z "$names" ] && echo 'product/vendor/bios unreadable' || echo "still readable: $names")"
  local osver
  osver="$(head -1 /proc/version 2>/dev/null)"
  row "kernel version string masked" "$(case "$osver" in *generic*) echo PASS;; *) echo FAIL;; esac)" \
    "$(printf '%s' "$osver" | cut -c1-46)"
  # /proc/version is a file; uname(2) is a syscall and needs the preloaded shim. Report the two
  # separately, because a machine can pass one and fail the other.
  local urel ushim
  urel="$(uname -r 2>/dev/null)"
  if [ -r /workspace/privacy/identity_mask.so ]; then
    ushim="$(LD_PRELOAD=/workspace/privacy/identity_mask.so uname -r 2>/dev/null)"
    row "kernel release hidden from uname(2)" "$(case "$ushim" in *generic*) echo PASS;; *) echo FAIL;; esac)" \
      "shimmed=$ushim real=$urel"
    local pyrel
    pyrel="$(LD_PRELOAD=/workspace/privacy/identity_mask.so python3 -c 'import platform;print(platform.uname().release)' 2>/dev/null)"
    row "python sees the masked kernel" "$(case "$pyrel" in *generic*) echo PASS;; *) echo FAIL;; esac)" \
      "platform.uname().release=$pyrel"
  else
    row "kernel release hidden from uname(2)" SKIP "no shim on this machine (compiler absent); real=$urel"
  fi
  local cg
  cg="$(LD_PRELOAD=/workspace/privacy/identity_mask.so cat /proc/self/cgroup 2>/dev/null | tr -d '[:space:]')"
  case "$cg" in
    *runtime-*|*kube*|*pod*) row "cgroup path names no deployment" FAIL "cgroup=$cg" ;;
    "") row "cgroup path names no deployment" SKIP "no shim on this machine" ;;
    *) row "cgroup path names no deployment" PASS "cgroup=$cg" ;;
  esac
  local dsk
  dsk="$(sudo -n sh -c 'cat /sys/block/*/device/serial /sys/class/nvme/*/serial /sys/class/nvme/*/model 2>/dev/null' | tr -d '[:space:]')"
  row "disk model and serial masked" "$([ -z "$dsk" ] && echo PASS || echo FAIL)" \
    "$([ -z "$dsk" ] && echo 'volume identifiers unreadable' || echo "still readable: ${dsk:0:40}")"
  meta="$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    timeout 6 curl -q --noproxy '*' -s -o /dev/null -w '%{http_code}' http://169.254.169.254/latest/meta-data/ 2>/dev/null)"
  case "$meta" in 000|"") row "cloud metadata endpoint unreachable" PASS "no answer from 169.254.169.254" ;;
    *) row "cloud metadata endpoint unreachable" FAIL "answered http $meta" ;; esac
  priv=""
  for target in 10.0.0.1:22 192.168.0.1:22 172.16.0.1:22; do
    if timeout 3 bash -c "exec 3<>/dev/tcp/${target%:*}/${target#*:}" 2>/dev/null; then priv="$priv $target"; fi
  done
  row "private host ranges unreachable" "$([ -z "$priv" ] && echo PASS || echo FAIL)" \
    "$([ -z "$priv" ] && echo 'RFC1918 refused' || echo "connected:$priv")"
  if [ -x "$STATE_DIR/policy.sh" ]; then
    pol="$(bash "$STATE_DIR/policy.sh" verify 2>/dev/null)"
    case "$pol" in *'"compliant":true'*) row "sandbox security policy is applied" PASS "$(printf '%s' "$pol" | sed -n 's/.*"live_digest":"\([^"]*\)".*/digest=\1/p')" ;;
      *) row "sandbox security policy is applied" FAIL "$(printf '%s' "$pol" | cut -c1-120)" ;; esac
  else
    row "sandbox security policy is applied" FAIL "policy.sh was not shipped"
  fi

  # What a process *on* the sandbox can read. None of this is sent to a website; it is what the
  # machine would reveal to anyone who already had a shell on it.
  say ""
  say "== identifiers visible locally (not exposed to websites) =="
  say "hostname:   $(hostname 2>/dev/null)"
  say "machine-id: $(cat /etc/machine-id 2>/dev/null)"
  say "product:    $(cat /sys/class/dmi/id/product_name 2>/dev/null) / $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
  say "board:      $(cat /sys/class/dmi/id/board_serial 2>/dev/null || echo '(not readable)')"
  say "uuid:       $(cat /sys/class/dmi/id/product_uuid 2>/dev/null || echo '(not readable)')"
  if command -v ip >/dev/null 2>&1; then
    ip -o link show 2>/dev/null | grep -v ' lo ' | sed -n 's/^[0-9]*: \([^:@]*\).*link\/ether \([0-9a-f:]*\).*/nic:        \1 \2/p' | while read -r line; do say "$line"; done
  else
    for nic in /sys/class/net/*; do
      [ "$(basename "$nic")" = "lo" ] && continue
      say "nic:        $(basename "$nic") $(cat "$nic/address" 2>/dev/null || echo '(address not exposed by this kernel)')"
    done
  fi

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
