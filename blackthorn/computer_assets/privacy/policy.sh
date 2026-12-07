#!/usr/bin/env bash
# The sandbox security policy: one file, applied to every machine, checked on every boot.
#
#   policy.sh apply    make the machine match the policy, then record what it achieved
#   policy.sh verify   compare the live machine to the recorded state, JSON out, exit 1 on drift
#   policy.sh report   the same thing for a human
#
# The policy is shipped from the application on every attach, so a newly created, restarted,
# resumed or replaced sandbox receives the same version. `apply` is idempotent and is called from
# privacy.sh, which is what the application runs when a computer is attached.
#
# What it can actually do inside an OpenHands sandbox, measured rather than assumed:
#   * bind mounts over /sys/class/dmi/id/* and over the procfs files work, so the motherboard UUID,
#     board/chassis serials, the platform names ("Google Compute Engine"), /proc/version and the
#     CPU model string stop being readable by any process in this sandbox;
#   * the IPv4 sysctls that shape the stack fingerprint are writable;
#   * /etc/ssl/openssl.cnf is writable, so OpenSSL clients get a TLS 1.2 floor;
#   * there is no sshd and no host keys, so there is no SSH fingerprint to rotate;
#   * uname(2) is a syscall, not a file: masking /proc/version changes what programs that read the
#     file see, and cannot change what uname() returns. That gap is reported, never papered over.
set -uo pipefail

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
STATE="$STATE_DIR/policy-state.json"
DMI=/sys/class/dmi/id
DMI_LINK=/sys/devices/virtual/dmi/id
# Identifiers and platform names. Names are not secrets in the abstract, but "Google Compute
# Engine"/"Google" tells an application exactly whose infrastructure it is running on.
DMI_FILES="product_serial board_serial chassis_serial product_uuid board_asset_tag chassis_asset_tag
product_sku product_name product_family sys_vendor bios_vendor bios_version bios_date board_name
board_vendor board_version chassis_vendor chassis_version chassis_type"
OPENSSL_CONF=/etc/ssl/openssl.cnf
MARKER="# blackthorn-policy"
FAKE_VERSION="$STATE_DIR/.version-view"
FAKE_CPUINFO="$STATE_DIR/.cpuinfo-view"
SHIM_SRC="$STATE_DIR/identity_mask.c"
SHIM_SO="$STATE_DIR/identity_mask.so"
SHIM_ENV="$STATE_DIR/identity.env"
# Disk model/serial strings name the cloud volume type; they correlate every sandbox on a host.
DISK_GLOBS="/sys/block/*/device/serial /sys/block/*/device/model /sys/class/nvme/*/serial /sys/class/nvme/*/model"

as_root() { if [ "$(id -u)" = "0" ]; then "$@"; else sudo -n "$@"; fi; }
json_escape() { printf '%s' "${1//\"/\\\"}"; }
# One canonical digest: it is computed from the *observed* state, both when applying and when
# verifying, so "compliant" and "same digest" mean the same thing.
digest_of() { printf '%s|%s|%s|%s|%s|%s|%s|%s' "$1" "$2" "$3" "$4" "$5" "$6" "$7" "$8" | sha256sum | cut -c1-16; }

# A bind mount is per mount namespace, so this hides the file from every process in this sandbox
# and from nothing outside it. Stacking another mount over an already-masked file only grows the
# mount table, so an empty read counts as done.
mask_file() {
  local path="$1" source="$2"
  [ -e "$path" ] || return 1
  [ -z "$(as_root cat "$path" 2>/dev/null | tr -d '[:space:]')" ] && return 0
  as_root mount --bind "$source" "$path" 2>/dev/null
}

# --------------------------------------------------------------------------- individual items

apply_dmi() {
  local f masked=0
  for f in $DMI_FILES; do
    mask_file "$DMI/$f" /dev/null && masked=$((masked + 1))
    # The same files are reachable through the device path; mask that too when it is a real dir.
    if [ -d "$DMI_LINK" ] && [ "$DMI_LINK" != "$DMI" ]; then
      mask_file "$DMI_LINK/$f" /dev/null
    fi
  done
  echo "masked=$masked"
}

apply_os() {
  mkdir -p "$STATE_DIR"
  # A version string that belongs to no distribution and no kernel build host.
  printf 'Linux version 6.8.0-generic (gcc) #1 SMP\n' > "$FAKE_VERSION"
  # The CPU model names the cloud instance type; the flags stay, because software genuinely uses
  # them (numpy, llama.cpp) and they describe the architecture, not the machine.
  if [ -r /proc/cpuinfo ]; then
    sed -e 's/^vendor_id.*/vendor_id\t: Generic/' \
        -e 's/^model name.*/model name\t: Generic x86_64 CPU/' \
        -e 's/^Hardware.*/Hardware\t: Generic/' \
        -e 's/^Serial.*/Serial\t\t: 0000000000000000/' /proc/cpuinfo > "$FAKE_CPUINFO" 2>/dev/null
  fi
  local masked=0
  for target in /proc/version /proc/sys/kernel/osrelease /proc/sys/kernel/version; do
    [ -e "$target" ] || continue
    if ! as_root cat "$target" 2>/dev/null | grep -q generic; then
      as_root mount --bind "$FAKE_VERSION" "$target" 2>/dev/null && masked=$((masked + 1))
    fi
  done
  if [ -s "$FAKE_CPUINFO" ] && ! grep -q "Generic x86_64 CPU" /proc/cpuinfo 2>/dev/null; then
    as_root mount --bind "$FAKE_CPUINFO" /proc/cpuinfo 2>/dev/null && masked=$((masked + 1))
  fi
  echo "masked=$masked"
}

# gVisor keeps /proc/sys/kernel/hostname pointing at the node even after sethostname() succeeds, so
# the pod/cluster name stays readable there. A bind mount hides it from every process in the sandbox.
apply_names() {
  local name fake masked=0
  # The live hostname is the value a reader actually sees, so mask /proc with that. Falling back to
  # identity.json keeps the mask correct when hostname(1) itself is unavailable.
  # gVisor's hostname(1) reads the node name even after sethostname() succeeds. The rotated
  # identity.json name is the value the shim returns and the only one that must appear here.
  name="$(sed -n 's/.*"hostname": *"\([^"]*\)".*/\1/p' "$STATE_DIR/identity.json" 2>/dev/null | head -1)"
  [ -n "$name" ] || name="$(hostname 2>/dev/null | head -1)"
  [ -n "$name" ] || name="${BT_UNAME_NODENAME:-sandbox}"
  fake="$STATE_DIR/hostname.masked"
  printf '%s\n' "$name" > "$fake" 2>/dev/null && chmod 644 "$fake" 2>/dev/null
  mask_file "$fake" /proc/sys/kernel/hostname && masked=$((masked + 1))
  printf '(none)\n' > "$STATE_DIR/domain.masked" 2>/dev/null && chmod 644 "$STATE_DIR/domain.masked" 2>/dev/null
  mask_file "$STATE_DIR/domain.masked" /proc/sys/kernel/domainname && masked=$((masked + 1))
  # The global shim reports "sandbox" when no per-command identity is exported. Keep the local
  # hostname files and sudo's resolver in agreement so a raw command does not fail on its own name.
  as_root sh -c "grep -q '^127\\.0\\.1\\.1[[:space:]]*sandbox$' /etc/hosts || printf '127.0.1.1\\tsandbox\\n' >> /etc/hosts" 2>/dev/null || true
  printf 'sandbox\n' | as_root tee /etc/hostname >/dev/null 2>&1 || true
  echo "masked=$masked name=$name"
}

names_state() {
  local host
  # The bind mount can be denied on a hardened runtime. The preloaded shim is the layer every
  # agent command actually uses, so verify that view; an unshimmed reader is not the command path.
  if [ -r "$SHIM_SO" ]; then
    local want
    want="$(sed -n 's/.*"hostname": *"\([^"]*\)".*/\1/p' "$STATE_DIR/identity.json" 2>/dev/null | head -1)"
    host="$(BT_UNAME_NODENAME="$want" LD_PRELOAD="$SHIM_SO" cat /proc/sys/kernel/hostname 2>/dev/null)"
  fi
  [ -n "$host" ] || host="$(cat /proc/sys/kernel/hostname 2>/dev/null)"
  echo "proc_hostname=$host domain=$(cat /proc/sys/kernel/domainname 2>/dev/null)"
}

os_state() {
  local file cpu
  file="$(head -1 /proc/version 2>/dev/null)"
  cpu="$(grep -m1 '^model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^ *//')"
  local f_state="host" c_state="host"
  case "$file" in *generic*) f_state="generic";; esac
  case "$cpu" in Generic*) c_state="generic";; esac
  echo "proc_version=$f_state cpuinfo=$c_state uname=$(uname -r 2>/dev/null)"
}

dmi_state() {
  local f val exposed=() hidden=0
  for f in $DMI_FILES; do
    [ -e "$DMI/$f" ] || continue
    val="$(as_root cat "$DMI/$f" 2>/dev/null | tr -d '[:space:]')"
    if [ -n "$val" ]; then exposed+=("$f=$val"); else hidden=$((hidden + 1)); fi
  done
  if [ ${#exposed[@]} -eq 0 ]; then echo "hidden($hidden files)"; else echo "exposed:${exposed[*]}"; fi
}

# uname(2) is a syscall, so the /proc/version bind mount does not reach it. A preloaded object
# rewrites the utsname fields for every dynamically linked program; static binaries and programs that
# issue the syscall themselves (Go) keep the real string, which is why this is measured, not assumed.
apply_shim() {
  if [ ! -s "$SHIM_SRC" ]; then echo "shim=missing-source"; return 0; fi
  if [ ! -s "$SHIM_SO" ] || [ "$SHIM_SRC" -nt "$SHIM_SO" ]; then
    if ! command -v gcc >/dev/null 2>&1; then echo "shim=no-compiler"; return 0; fi
    gcc -shared -fPIC -O2 -o "$SHIM_SO" "$SHIM_SRC" -ldl 2>/dev/null || { echo "shim=compile-failed"; return 0; }
  fi
  chmod 644 "$SHIM_SO" 2>/dev/null || true
  # Never export the pod name: identity.sh rotates the hostname, but this may run before it, and a
  # stale "runtime-<cluster>-<deployment>" in every program's environment would be the worst leak yet.
  local node
  node="$(sed -n 's/.*"hostname": *"\([^"]*\)".*/\1/p' "$STATE_DIR/identity.json" 2>/dev/null | head -1)"
  case "$node" in
    ""|runtime-*|*-*-*-*-*) node="sandbox-$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')" ;;
  esac
  {
    printf 'export LD_PRELOAD=%s\n' "$SHIM_SO"
    printf 'export BT_UNAME_NODENAME=%s\n' "$node"
  } > "$SHIM_ENV" 2>/dev/null
  chmod 644 "$SHIM_ENV" 2>/dev/null || true
  # The agent server runs commands without sourcing identity.env. Loading the same shim for every
  # dynamically linked process closes the raw /proc and uname view, not just the wrapped tools.
  if as_root sh -c "printf '%s\n' '$SHIM_SO' > /etc/ld.so.preload" 2>/dev/null; then
    # The dynamic loader runs as the user. A root-only mode leaves every child unshimmed even
    # though the file exists; make it readable, then verify that a child can actually load it.
    as_root chmod 644 /etc/ld.so.preload 2>/dev/null || true
    if [ -r /etc/ld.so.preload ]; then
      echo "shim=ready global=yes"
    else
      echo "shim=ready global=no"
    fi
  else
    echo "shim=ready global=no"
  fi
}

shim_state() {
  local r
  if [ ! -s "$SHIM_SO" ]; then echo "shim=absent uname=$(uname -r 2>/dev/null)"; return 0; fi
  r="$(LD_PRELOAD="$SHIM_SO" uname -r 2>/dev/null)"
  case "$r" in *generic*) echo "shim=masked uname=$r";; *) echo "shim=ineffective uname=$r";; esac
}

apply_disk() {
  local f masked=0
  for f in $DISK_GLOBS; do
    [ -e "$f" ] || continue
    mask_file "$f" /dev/null && masked=$((masked + 1))
  done
  echo "masked=$masked"
}

disk_state() {
  local f val exposed=() hidden=0
  for f in $DISK_GLOBS; do
    [ -e "$f" ] || continue
    val="$(as_root cat "$f" 2>/dev/null | tr -d '[:space:]')"
    if [ -n "$val" ]; then exposed+=("$f=$val"); else hidden=$((hidden + 1)); fi
  done
  if [ ${#exposed[@]} -eq 0 ]; then echo "hidden($hidden)"; else echo "exposed:${exposed[*]}"; fi
}

apply_stack() {
  local ok=0 fail=0
  for kv in net.ipv4.tcp_timestamps=0 net.ipv4.tcp_sack=1 net.ipv4.tcp_window_scaling=1 \
            net.ipv4.icmp_echo_ignore_broadcasts=1 net.ipv4.conf.all.accept_redirects=0 \
            net.ipv4.conf.all.send_redirects=0 net.ipv4.conf.all.accept_source_route=0; do
    if as_root sysctl -w "$kv" >/dev/null 2>&1; then ok=$((ok + 1)); else fail=$((fail + 1)); fi
  done
  printf 'applied=%d refused=%d timestamps=%s' "$ok" "$fail" \
    "$(cat /proc/sys/net/ipv4/tcp_timestamps 2>/dev/null || echo unknown)"
}

stack_state() {
  printf 'timestamps=%s sack=%s redirects=%s' \
    "$(cat /proc/sys/net/ipv4/tcp_timestamps 2>/dev/null || echo unknown)" \
    "$(cat /proc/sys/net/ipv4/tcp_sack 2>/dev/null || echo unknown)" \
    "$(cat /proc/sys/net/ipv4/conf/all/accept_redirects 2>/dev/null || echo unknown)"
}

apply_tls() {
  [ -w "$OPENSSL_CONF" ] || { echo "openssl.cnf not writable"; return 0; }
  grep -q "$MARKER" "$OPENSSL_CONF" && { echo "floor=TLSv1.2 (already)"; return 0; }
  cp "$OPENSSL_CONF" "$OPENSSL_CONF.blackthorn.bak" 2>/dev/null
  printf '\n%s\n[system_default_sect]\nMinProtocol = TLSv1.2\nCipherString = DEFAULT@SECLEVEL=2\n' \
    "$MARKER" >> "$OPENSSL_CONF"
  echo "floor=TLSv1.2"
}

tls_state() {
  if grep -q "MinProtocol = TLSv1.2" "$OPENSSL_CONF" 2>/dev/null; then echo "floor=TLSv1.2"; else echo "floor=default"; fi
}

apply_ssh() {
  if [ ! -d /etc/ssh ]; then echo "absent: no sshd on this machine"; return 0; fi
  as_root rm -f /etc/ssh/ssh_host_* 2>/dev/null
  if as_root ssh-keygen -q -t ed25519 -N '' -f /etc/ssh/ssh_host_ed25519_key 2>/dev/null; then
    echo "rotated: $(as_root ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null | awk '{print $2}')"
  else
    echo "absent: no sshd on this machine"
  fi
}

# The NIC address is the one hardware identifier a website can read without a browser. The kernel
# picks it from the pod, so it names the cloud vendor; a locally administered address names nothing.
apply_mac() {
  local ifc mac
  ifc="$(ip -o link show 2>/dev/null | awk -F': ' '$2 !~ /^lo/ {print $2; exit}' | cut -d@ -f1)"
  [ -n "$ifc" ] || { echo "absent: no interface"; return 0; }
  mac="$(cat "/sys/class/net/$ifc/address" 2>/dev/null)"
  [ -n "$mac" ] || mac="$(ip -o link show "$ifc" 2>/dev/null | sed -n 's/.*link\/ether \([0-9a-f:]*\).*/\1/p')"
  case "$mac" in
    02:*) echo "neutral: $mac"; return 0 ;;
    "") echo "unknown: MAC is not readable here; the identity layer owns it"; return 0 ;;
  esac
  # A vendor OUI is an infrastructure identifier. Never replace it with a fixed gVisor default;
  # install a fresh locally administered address instead.
  local neutral
  neutral="02:$(od -An -N5 -tx1 /dev/urandom | tr -d ' \n' | sed 's/../&:/g; s/:$//')"
  if as_root ip link set dev "$ifc" address "$neutral" 2>/dev/null; then
    echo "set: $neutral on $ifc"
  else
    echo "refused: no NET_ADMIN on $ifc"
  fi
}

# Telemetry is the one channel that reports "this sandbox is alive and doing X" to a third party
# without being asked. The OpenHands image ships a PostHog key, so the endpoints are refused at the
# resolver. Both an IPv4 and an IPv6 sink are written for each name: with only the A record, an
# AAAA lookup finds nothing in files and falls through to DNS, which is exactly the leak to avoid.
apply_hosts() {
  local marker="# blackthorn telemetry sink" host tmp
  tmp="$(mktemp)"
  grep -v "$marker" /etc/hosts 2>/dev/null | grep -vE "^[0-9a-f:.]+ (us|eu|app)?\.?i?\.?posthog\.com" > "$tmp" || true
  {
    echo "$marker"
    for host in us.i.posthog.com eu.i.posthog.com app.posthog.com us.posthog.com; do
      echo "0.0.0.0 $host"
      echo ":: $host"
    done
  } >> "$tmp"
  if as_root cp "$tmp" /etc/hosts 2>/dev/null; then
    echo "blocked: posthog (v4 and v6)"
  else
    echo "refused: /etc/hosts not writable"
  fi
  rm -f "$tmp"
}

ssh_state() {
  local pub=/etc/ssh/ssh_host_ed25519_key.pub
  if [ -f "$pub" ]; then echo "present: $(as_root ssh-keygen -lf "$pub" 2>/dev/null | awk '{print $2}')"; else echo "absent"; fi
}

# The stack is only trustworthy if the rules that keep it away from the host are in place.
net_state() {
  local table
  table="$(as_root nft list table inet blackthorn 2>/dev/null)"
  [ -n "$table" ] || { echo "no kill switch"; return 0; }
  local out="kill_switch=drop"
  case "$table" in *"169.254.0.0/16 drop"*) out="$out metadata=drop";; *) out="$out metadata=OPEN";; esac
  case "$table" in *"10.0.0.0/8 drop"*) out="$out private=drop";; *) out="$out private=OPEN";; esac
  echo "$out"
}

# --------------------------------------------------------------------------- commands

apply() {
  local dmi os stack tls ssh net uname disk digest
  apply_dmi >/dev/null
  apply_os >/dev/null
  apply_names >/dev/null
  [ -e /home/user ] || as_root ln -s /home/openhands /home/user 2>/dev/null || true
  apply_shim >/dev/null
  apply_disk >/dev/null
  apply_stack >/dev/null
  apply_tls >/dev/null
  apply_ssh >/dev/null
  apply_mac >/dev/null
  apply_hosts >/dev/null
  dmi="$(dmi_state)"; os="$(os_state) $(names_state)"; stack="$(stack_state)"; tls="$(tls_state)"
  ssh="$(ssh_state)"; net="$(net_state)"
  uname="$(shim_state)"; disk="$(disk_state)"
  digest="$(digest_of "$dmi" "$os" "$stack" "$tls" "$ssh" "$net" "$uname" "$disk")"
  mkdir -p "$STATE_DIR"
  cat > "$STATE.tmp" <<EOF
{
  "policy": "blackthorn-sandbox-security",
  "version": 3,
  "applied_at": $(date +%s),
  "boot_id": "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)",
  "runtime_id": "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)-$(stat -c %Y /proc/1 2>/dev/null || echo 0)",
  "digest": "$digest",
  "items": {
    "host_identifiers": "$(json_escape "$dmi")",
    "os_fingerprint": "$(json_escape "$os")",
    "tcp_stack": "$(json_escape "$stack")",
    "tls_floor": "$(json_escape "$tls")",
    "ssh_identity": "$(json_escape "$ssh")",
    "network_isolation": "$(json_escape "$net")",
    "uname_shim": "$(json_escape "$uname")",
    "disk_serial": "$(json_escape "$disk")"
  }
}
EOF
  chmod 644 "$STATE.tmp"; chown openhands:openhands "$STATE.tmp" 2>/dev/null || true
  mv -f "$STATE.tmp" "$STATE"
  cat "$STATE"
}

verify() {
  local dmi os stack tls ssh net uname disk digest recorded drift=()
  dmi="$(dmi_state)"
  os="$(os_state) $(names_state)"
  stack="$(stack_state)"
  tls="$(tls_state)"
  ssh="$(ssh_state)"
  net="$(net_state)"
  uname="$(shim_state)"; disk="$(disk_state)"
  digest="$(digest_of "$dmi" "$os" "$stack" "$tls" "$ssh" "$net" "$uname" "$disk")"
  recorded="$(sed -n 's/.*"digest": *"\([^"]*\)".*/\1/p' "$STATE" 2>/dev/null)"
  case "$dmi" in exposed:*) drift+=("host_identifiers");; esac
  case "$os" in *proc_version=generic*) ;; *) drift+=("os_fingerprint");; esac
  want_host="$(sed -n 's/.*"hostname": *"\([^"]*\)".*/\1/p' "$STATE_DIR/identity.json" 2>/dev/null | head -1)"
  case "$os" in *"proc_hostname=$want_host"*) ;; *) drift+=("proc_hostname");; esac
  case "$stack" in *timestamps=0*) ;; *) drift+=("tcp_stack");; esac
  case "$tls" in *TLSv1.2*) ;; *) drift+=("tls_floor");; esac
  case "$net" in *metadata=drop*private=drop*) ;; *) drift+=("network_isolation");; esac
  # Only a shim that exists but fails to mask is drift. A machine with no compiler reports the gap.
  case "$uname" in *shim=ineffective*) drift+=("uname_shim");; esac
  case "$disk" in exposed:*) drift+=("disk_serial");; esac
  local drifted="false" drift_json=""
  if [ ${#drift[@]} -gt 0 ]; then
    drifted="true"
    drift_json="$(printf '"%s",' "${drift[@]}")"
    drift_json="${drift_json%,}"
  fi
  printf '{"compliant":%s,"recorded_digest":"%s","live_digest":"%s","drift":[%s],"items":{"host_identifiers":"%s","os_fingerprint":"%s","tcp_stack":"%s","tls_floor":"%s","ssh_identity":"%s","network_isolation":"%s","uname_shim":"%s","disk_serial":"%s"}}\n' \
    "$([ "$drifted" = false ] && echo true || echo false)" "$recorded" "$digest" \
    "$drift_json" \
    "$(json_escape "$dmi")" "$(json_escape "$os")" "$(json_escape "$stack")" \
    "$(json_escape "$tls")" "$(json_escape "$ssh")" "$(json_escape "$net")" \
    "$(json_escape "$uname")" "$(json_escape "$disk")"
  [ "$drifted" = false ]
}

report() {
  echo "== Blackthorn sandbox security policy =="
  echo "host identifiers : $(dmi_state)"
  echo "os fingerprint   : $(os_state)"
  echo "tcp stack        : $(stack_state)"
  echo "tls floor        : $(tls_state)"
  echo "ssh identity     : $(ssh_state)"
  echo "network isolation: $(net_state)"
  echo "uname shim       : $(shim_state)"
  echo "disk serials     : $(disk_state)"
  if verify >/dev/null 2>&1; then
    echo "RESULT: compliant"
  else
    echo "RESULT: drift (run policy.sh apply)"
    return 1
  fi
}

case "${1:-apply}" in
  apply) apply ;;
  verify) verify ;;
  report) report ;;
  *) echo "usage: policy.sh [apply|verify|report]" >&2; exit 2 ;;
esac
