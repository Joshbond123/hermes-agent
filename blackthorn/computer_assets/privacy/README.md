# Privacy layer — what it does, what it proves, what it cannot do

This directory is copied into every sandbox at `/workspace/privacy` and re-applied on every boot.

| file | role |
| --- | --- |
| `privacy.sh` | builds the network path, the nftables kill switch, DNS redirection, `verify`, `probe`, `rotate`, and the fail-closed `quarantine` |
| `identity.sh` | makes the machine's own identifiers generic for the current boot |
| `browser.sh` | launches the browser through the layer with WebRTC and persistence removed |
| `check.sh` | runs every probe and prints PASS/FAIL, exit 0 only when all pass |
| `katzenpost.sh` | installs and runs the Katzenpost client through Tor (messaging only), and reports what it cannot do |
| `identity_mask.c` | preloaded object: rewrites `uname(2)`, `gethostname(2)` and redirects reads of `/proc/*/cgroup` |

## Path

The default is `vpn`. A Tor exit is publicly enumerable and many services refuse it by address, so
the traffic exit is the Proton WireGuard endpoint. Tor still runs, but only as the DNS transport:
system lookups go to its DNSPort, whose circuits themselves ride WireGuard. Services never see a
Tor exit, and the sandbox's own address never appears.

```
agent / curl / browser
   └─ SOCKS 127.0.0.1:25344 (wireproxy, userspace WireGuard)
         └─ Proton endpoint 149.22.82.55:51820 → internet

DNS: every :53 query (UDP and TCP) → dns_relay.py 127.0.0.1:5354
       A, AAAA, PTR → Tor DNSPort 127.0.0.1:5353
       MX, TXT, NS, SOA, SRV, CAA... → Tor SOCKS → public resolver over TLS (853)
         └─ Tor Socks5Proxy 127.0.0.1:25344 → Proton → internet
```

`vpn+tor` is one setting away (panel button, `privacy.sh mode vpn+tor`, or
`BLACKTHORN_PRIVACY_MODE`). It adds privoxy at 8118 and carries the traffic through Tor on top of
WireGuard:

```
agent / curl / browser
   └─ HTTP 127.0.0.1:8118 (privoxy) ──┐
   └─ SOCKS 127.0.0.1:9050 (tor)  ────┤
                                      └─ SOCKS 127.0.0.1:25344 (wireproxy)
                                            └─ Proton endpoint → Tor network → internet
```

### Why the order is Proton-first, not Tor-first

The requested chain "Tor first, then Proton" would require the Proton tunnel itself to run over a
Tor circuit. WireGuard is UDP, and Tor carries TCP streams; `wireproxy` terminates WireGuard over
UDP and cannot tunnel its handshake through a SOCKS proxy. The OpenVPN transport can run over TCP,
but the supplied account has WireGuard credentials only and no OpenVPN profile/CA. Shipping an
unverified OpenVPN-over-Tor chain would either fail closed (no network) or silently fall back to a
direct connection, so it is not offered as a mode. The default `vpn` path is the closest valid
alternative: Proton is the traffic exit, and Tor is still used for DNS. `vpn+tor` is available when
a Tor exit is acceptable; it is explicitly Tor-final, not Proton-final.

The kill switch is `nft` table `inet blackthorn`, output policy `drop`, allowing loopback, replies
to connections the machine did not open (the OpenHands control plane), and UDP to the WireGuard
endpoint only. If the tunnel dies, egress stops rather than falling back to the host network.

## Enforcement: the computer is not ready until this passes

`verify` writes a single `passed` verdict, for one boot and one profile, from live probes: direct
egress blocked, the VPN exit reachable, Tor confirmed in `vpn+tor`, DNS answered from inside the
tunnel (`resolver.dnscrypt.info` reports a public resolver, not the cluster resolver), IPv6 blocked,
the kill switch held with the tunnel process killed, and no WebRTC candidate that names a local
address. It waits for Tor to bootstrap before measuring, and after the kill-switch failover test it
waits for the replacement tunnel and re-measures DNS; a verdict never describes the tunnel that was
killed.

The control plane treats that file as the only proof:

- `ready = applied AND live status ok AND a fresh passing verify for the current boot AND the
  machine's `profile_id` matches the profile this deployment configured`.
- `OpenHandsComputer.ensure_running` raises `privacy_blocked` and sets `BLOCKED` when `ready` is
  false; every tool call checks the same flag and refuses.
- A status file from an earlier boot is stale, not "applied": a resumed container has no processes.
- The watchdog probes every 120s, re-verifies when the proof expires, and re-applies on failure.
- When recovery does not produce a pass, `quarantine` removes the resolver and installs the
  default-deny policy, so the machine has no egress until a later apply and verify succeed.
- Direct networking is the default and is selected by the header toggle. It removes the proxy,
  DNS redirect, installer proxy and kill-switch restrictions, but provides no VPN/Tor or no-leak
  guarantee. `BLACKTHORN_PRIVACY_REQUIRED=1` requests the protected gate for a development
  deployment; a saved header choice takes precedence.

## Identifiers: local versus remote

Nothing below is sent to a website by the operating system. It becomes remote the moment an
application reads it and transmits it, which is why the browser is treated as the risky one.

| identifier | before | after | who can see it |
| --- | --- | --- | --- |
| hostname | `runtime-hspojcqzlyidpbhn-86b9df4c4f-r5c7k` (names cluster + deployment) | `sandbox-<8 hex>`, new each boot, exported to children | local processes; leaks into some HTTP clients and logs |
| `/proc/sys/kernel/hostname` | the GKE node name (`gke-prod-runtime-sysbox-...`) even after `sethostname()` | bind-mounted over with the rotated name | local processes only |
| `/etc/hosts` | the pod name and deployment (`runtime-...`) | deployment lines removed; only loopback and the rotated name remain | local processes only |
| process environment | `OH_*`, `OPENHANDS_*`, `RUNTIME_*`, `KUBERNETES_*`, `AI_AGENT` | unset by `env.scrub` before every agent command | local processes; a command that forwards its environment |
| `/etc/machine-id` | image-wide constant, identical on every sandbox built from that image | 32 random hex, new each boot | local processes; the classic cross-session correlator |
| MAC | assigned by the runtime when the sandbox starts | a random locally administered address, set once per machine and then kept; it is put back if the WireGuard tunnel stops answering, and `BT_MAC_RANDOMIZE=0` turns it off | local processes and the local L2 segment; never sent to a website |
| clock / locale | already UTC, `C.UTF-8` | enforced UTC, `C.UTF-8`, exported to children | JS in a browser, HTTP headers |
| IPv6 | disabled at sysctl | enforced disabled, plus no route | nobody: no v6 egress exists |
| DMI serial, board serial, product UUID | empty strings in this runtime | unchanged (nothing to mask) | local only |
| TPM | absent (`/dev/tpm*` missing) | unchanged | nobody |
| disk serial | `nvme_card-pd` placeholder, not a real serial | unchanged | local only |
| public IP | datacentre address | Proton VPN exit (`vpn`), or a Tor exit (`vpn+tor`) | every server you contact |
| browser | stock Chromium profile | fixed generic UA with no product name, UTC, en-US, ephemeral profile, proxy-only, WebRTC candidates suppressed | every site you visit |

The two identifiers that a bind mount cannot reach are handled by `identity_mask.c`, which
`policy.sh` compiles and every agent command preloads through `identity.env`:

| identifier | how it is read | what the shim does |
| --- | --- | --- |
| kernel release | `uname(2)` syscall, never a file | returns `6.8.0-generic` / `#1 SMP` |
| hostname in `utsname` | `uname(2)` | returns `sandbox-<8 hex>` |
| hostname | `gethostname(2)` syscall | returns `sandbox-<8 hex>` even if the UTS namespace cannot be renamed |
| container path | `/proc/self/cgroup` (generated per process, cannot be bind-mounted) | reads redirect to a generic `0::/` |

Measured, not assumed: `check.sh` runs the same reads through the shim and reports PASS/FAIL for
each. The shim cannot reach statically linked binaries or a program that issues the syscall itself
(Go does); those still see the real kernel release, which is why the check is a measurement rather
than a guarantee.

## Katzenpost

Katzenpost is a mix network, not a tunnel. From the project's README
(<https://github.com/katzenpost/katzenpost>): `kpclientd` is the client daemon, applications
(`katzenqt`, `hushphone`) speak its own protocol, the public network is `namenlos`, and the project
describes itself as "pre-alpha and has not been audited". There is no SOCKS or HTTP proxy
interface, so it cannot carry the agent's web traffic.

It does have an `[UpstreamProxy]` setting, and that is what makes it usable here. Measured on this
sandbox: with `Type = "socks5"`, `Address = "127.0.0.1:9050"`, `kpclientd` 0.0.113 (installed from
the official release, SHA256 checked against the published `SHA256SUMS`) reported
`Connected to gateway haywood.` about five seconds after start, with the kill switch untouched and
no UDP path opened. Without the upstream proxy it only listens: the gateway connection it wants is
UDP, which the kill switch drops by design.

So the honest verdict is: a metadata-protected *messaging* transport layered on Tor, reachable
from this machine with no firewall exception, and not a general-purpose proxy, VPN, or Tor
replacement. It is opt-in (`katzenpost.sh start|status|stop`) because it is pre-alpha and
unaudited, and because nothing on this machine speaks its protocol yet.

## Limits, stated plainly

* The exit sees the destination and, for plain HTTP, the content. TLS still protects content.
* Traffic correlation by a global observer (both ends) is not solved by Tor alone.
* The sandbox is not "untraceable". It is not directly identifiable by address, hostname,
  machine-id, MAC, WebRTC, DNS, or IPv6 from a website's point of view, and that claim is tested
  by `check.sh`, not asserted.
* Any process with root on the sandbox can read `identity.json` and undo the layer.
* The identity rotates per container, not per request: two requests in the same boot share a
  hostname and machine-id. `privacy.sh rotate` changes the exit circuit, not the machine.
* A hardware identifier the runtime exposes to root (`/sys/class/dmi/id/*`) cannot be rewritten;
  it is reported by `check.sh` and never sent anywhere unless an application does it.

## Recovery

`apply` is idempotent and runs on every attach, so a paused, resumed, or replaced sandbox
re-creates processes, rules and identity. If the tunnel is down, `privacy.sh apply` restarts it;
if the interface change broke the tunnel, `identity.sh` restores the previous MAC by itself.
Logs: `/workspace/privacy/privacy.log`, `/workspace/privacy/tor.log`.

## The security policy (`policy.sh`)

One file, applied to every machine, verified on every boot. `privacy.sh apply` calls it, and
`/api/computer/policy` reads it back, so the state of a sandbox is never a guess.

| item | what it does | measured limit |
|---|---|---|
| host identifiers | bind-mounts `/dev/null` over 19 DMI files: UUID, board/chassis serials, SKU, and the platform names (`Google Compute Engine`, `Google`) | `uname(2)` is a syscall; the kernel release it returns cannot be changed from inside |
| OS fingerprint | `/proc/version`, `/proc/sys/kernel/osrelease`, `/proc/sys/kernel/version` show `6.8.0-generic`; `/proc/cpuinfo` shows `Generic x86_64 CPU` and keeps its feature flags | programs that call `uname()` still see the host release |
| TCP stack | `tcp_timestamps=0`, ICMP redirects and source routing off | JA4/TLS fingerprints belong to the client library, not to this file |
| TLS floor | `MinProtocol = TLSv1.2` in `/etc/ssl/openssl.cnf` | only applies to OpenSSL-based clients |
| SSH identity | no sshd is installed, so there is no host key to fingerprint; one is generated per boot if sshd ever appears | — |
| network isolation | nftables drops new egress to `169.254/16`, `10/8`, `172.16/12`, `192.168/16`, `100.64/10`, `fe80::/10` | inbound connections from the control plane are untouched |

`policy.sh verify` prints JSON: `compliant`, `recorded_digest`, `live_digest`, `drift[]` and the six
items. `POST /api/computer/policy/apply` re-applies it, which is also how drift is repaired. Because
the scripts are shipped on every attach, a new, restarted, resumed or replaced sandbox gets the same
policy — including when the deployment has no Proton profile at all.

Bind mounts live in the container's mount namespace, so masking disappears with the container and is
re-applied on the next attach. Nothing is written to the host.

## The agent runtime's own connections

**Tor's entry guards are tested, not trusted.** Tor replaces a guard it cannot reach, but it keeps one
that accepts the connection and then builds no circuits. `tor_guard.py` asks each guard in use for a
one-hop circuit every minute and excludes one that builds none, for twelve hours, as long as another
guard answers. With one such guard in use a new connection took a median of 7.6 s and a third failed;
without it 0.4 s. `sudo python3 /workspace/privacy/tor_guard.py check` shows the current state.

**The proxy hop is fail-closed for TLS.** Public proxy lists are off by default: an IP-echo answer
is not proof that a proxy will not intercept another site's certificate. An explicitly enabled or
owner-supplied exit must return a real IP echo and complete verified TLS handshakes to independent
HTTPS destinations before it is used. When no such exit is available, traffic ends at the Tor exit;
`exit_layer` in the status says so. A proxy of your own in `BLACKTHORN_EXIT_PROXIES` is tried first,
and public-list discovery requires the explicit `BT_ALLOW_PUBLIC_EXITS=1` opt-in.

The platform's runtime starts before this layer exists and opens its own TLS connections to its
controller without using the proxy. The firewall sends those to a local relay (`tunnel_proxy.py`,
port 25346), which carries each one through the tunnel's SOCKS port unchanged; nothing is
decrypted. Connections already open when the rules are installed are closed once so the runtime
opens them again through the relay. Only connections of the regular user are redirected: the leak
check's direct probe runs as root and must keep measuring the firewall. Private addresses are
never redirected, because the provider's own control channel is only reachable on its network.
