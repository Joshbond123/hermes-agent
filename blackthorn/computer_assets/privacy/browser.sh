#!/usr/bin/env bash
# Launch the computer's browser without handing it a fingerprint or a direct route out.
#
#   browser.sh https://example.com     normal window, hardened
#   browser.sh --probe                 headless: print what a page can read, including WebRTC
#
# The browser is the one application on the machine that runs untrusted code from websites, so it
# is the one place where a local identifier becomes a remote one. Three things are enforced:
#   * every request goes through the layer's proxy, so no direct connection is possible;
#   * WebRTC cannot gather host candidates, so the machine's real addresses never reach a page;
#   * the profile is a fresh temporary directory each run, so nothing persists between sessions.
set -uo pipefail

STATE_DIR="${BT_PRIVACY_DIR:-/workspace/privacy}"
PROXY_ENV="$STATE_DIR/proxy.env"
PROXY="${BT_BROWSER_PROXY:-http://127.0.0.1:8118}"
UA="${BT_BROWSER_UA:-Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36}"

[ -f "$PROXY_ENV" ] && { set -a; . "$PROXY_ENV"; set +a; }
[ "$(cat "$STATE_DIR/status.json" 2>/dev/null | sed -n 's/.*"mode": *"\([^"]*\)".*/\1/p')" = "vpn" ] && PROXY="${BT_BROWSER_PROXY:-http://127.0.0.1:25345}"

BROWSER="${BT_BROWSER:-}"
if [ -z "$BROWSER" ]; then
  for candidate in chromium chromium-browser google-chrome google-chrome-stable firefox; do
    command -v "$candidate" >/dev/null 2>&1 && { BROWSER="$candidate"; break; }
  done
fi
[ -n "$BROWSER" ] || { echo "no browser is installed on this computer" >&2; exit 3; }

PROFILE="$(mktemp -d /tmp/bt-browser.XXXXXX)"
trap 'rm -rf "$PROFILE"' EXIT

# What a page can read from the browser itself. The page reports it, so nothing here is assumed.
PROBE_HTML='data:text/html,<html><body><pre id=o>pending</pre><script>
const r={};
r.ua=navigator.userAgent; r.platform=navigator.platform;
r.languages=navigator.languages; r.timeZone=Intl.DateTimeFormat().resolvedOptions().timeZone;
r.cores=navigator.hardwareConcurrency; r.memory=navigator.deviceMemory;
r.screen=[screen.width,screen.height,screen.colorDepth]; r.dpr=window.devicePixelRatio;
r.touch=navigator.maxTouchPoints; r.webdriver=navigator.webdriver;
const ice=[];
try{
  const pc=new RTCPeerConnection({iceServers:[]});
  pc.createDataChannel("p");
  pc.onicecandidate=e=>{if(e.candidate&&e.candidate.candidate)ice.push(e.candidate.candidate)};
  pc.createOffer().then(o=>pc.setLocalDescription(o)).catch(()=>{});
}catch(e){r.webrtcError=String(e)}
setTimeout(()=>{r.ice=ice;document.getElementById("o").textContent=JSON.stringify(r,null,1)},1800);
</script></body></html>'

if [ "${1:-}" = "--probe" ]; then
  case "$BROWSER" in
    *chromium*|*chrome*)
      timeout 120 "$BROWSER" --headless=new --no-sandbox --disable-gpu --no-first-run \
        --user-data-dir="$PROFILE" --proxy-server="$PROXY" \
        --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
        --webrtc-ip-handling-policy=disable_non_proxied_udp \
        --disable-features=WebRtcHideLocalIpsWithMdns,MediaRouter,OptimizationHints \
        --user-agent="$UA" --lang=en-US --window-size=1280,800 \
        --virtual-time-budget=4000 --dump-dom "$PROBE_HTML" 2>/dev/null |
        tr '\n' ' ' | sed -n 's/.*<pre id="o">//p' | sed 's/<\/pre>.*//'
      ;;
    *firefox*)
      timeout 120 "$BROWSER" --headless --profile "$PROFILE" --screenshot /dev/null "$PROBE_HTML" \
        >/dev/null 2>&1
      echo '{"note":"firefox headless cannot dump the DOM; open the page in the window instead"}'
      ;;
  esac
  exit 0
fi

[ "$#" -ge 1 ] || { echo "usage: browser.sh URL | browser.sh --probe" >&2; exit 2; }

case "$BROWSER" in
  *firefox*)
    cat > "$PROFILE/user.js" <<EOF
user_pref("network.proxy.type", 1);
user_pref("network.proxy.http", "127.0.0.1");
user_pref("network.proxy.http_port", $(printf '%s' "$PROXY" | sed 's/.*:\([0-9]*\).*/\1/'));
user_pref("network.proxy.share_proxy_settings", true);
user_pref("network.proxy.socks_remote_dns", true);
user_pref("media.peerconnection.enabled", false);
user_pref("privacy.resistFingerprinting", true);
user_pref("privacy.trackingprotection.enabled", true);
user_pref("toolkit.telemetry.enabled", false);
EOF
    exec env TZ=UTC LANG=C.UTF-8 "$BROWSER" --profile "$PROFILE" --no-remote "$1"
    ;;
  *)
    exec env TZ=UTC LANG=C.UTF-8 "$BROWSER" \
      --user-data-dir="$PROFILE" --proxy-server="$PROXY" \
      --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
      --webrtc-ip-handling-policy=disable_non_proxied_udp \
      --disable-features=WebRtcHideLocalIpsWithMdns,MediaRouter,OptimizationHints \
      --user-agent="$UA" --lang=en-US --window-size=1280,800 --no-first-run \
      --no-default-browser-check --disable-background-networking --disable-sync \
      "$1"
    ;;
esac
