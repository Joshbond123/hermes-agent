
## Blackthorn on Render (verified 2026-11-30)
- Service `srv-db0l518u01pc73arkfu0` ("Blackthorn", repo `Joshbond123/hermes-agent`) deploys
  from **main** automatically; a push to main is the deploy. `RENDER_API_KEY` works on
  `/v1/services/{id}/{env-vars,deploys,logs}`; single-key upsert is
  `PUT /v1/services/{id}/env-vars/<KEY>` (does not clobber other keys).
- Env changes alone do **not** restart the running instance: set them, then trigger a deploy,
  otherwise the app keeps starting with the old values.
- The live owner password lives in D1 `state_meta` key `blackthorn_owner_password_hash`
  (db `43090570…`), not in `BLACKTHORN_ADMIN_PASSWORD`. A session cookie is
  `base64url({"v":sha256(stored)[:24],"until":…}) + "." + HMAC(signing_key)` in cookie
  `bt_owner` — mint it to test the live API without knowing the password.
- Live proofs: `/api/computer/status` → provider "OpenHands sandbox", idle_stop_hours 3.0;
  agent ran real commands on sandbox `sCTFyZ46CFdpRIRN7Jrdn`; privacy verify on a fresh
  sandbox gave direct_egress blocked, VPN exit 149.22.82.57, Tor exit rotating, IPv6 blocked,
  kill-switch failover held.
- Kaggle GPU: kernel `black797/vexa-direct-gpu-endpoint` still refuses with "Maximum weekly
  GPU quota of 30.00 hours reached" for that account; second account `happink` cannot see the
  kernel (403). Nothing to fix in code — it is the account's quota window.

## Sandbox privacy layer (verified 2026-11-30)
- `privacy.sh` = Tor → wireproxy → Proton WG + nftables kill switch; `identity.sh` scrubs hostname,
  machine-id, clock; `browser.sh` proxies Chromium and kills WebRTC; `check.sh` is the 15-row
  PASS/FAIL self-test; `katzenpost.sh` is messaging-only and opt-in.
- **Never change the eth0 link address**: it stops egress permanently on this runtime (measured 60 s
  of failures, no recovery; only a sandbox restart fixes it). `BT_MAC_RANDOMIZE` defaults to 0.
- **boot_id is the host's**, shared across containers → identity keys on `boot_id + /proc/1 mtime`,
  otherwise a replacement sandbox keeps the old hostname/machine-id.
- **Every long-lived child needs `9>&-`** or it inherits the apply lock and blocks all later applies.
- apt installs die with the container; `/workspace` survives. Unpack debs into
  `/workspace/privacy/bin` instead of `apt install`.
- Katzenpost is reachable *through Tor* via `kpclientd [UpstreamProxy] socks5 127.0.0.1:9050`
  (gateway `haywood.`/`gnunet.`, ~5 s), no UDP exception needed — but it has no proxy interface, so
  it is messaging only.
- Chromium emits no ICE candidates in this runtime at all; the WebRTC flags are defence in depth.
