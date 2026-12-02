# Privacy layer — what it does, what it proves, what it cannot do

This directory is copied into every sandbox at `/workspace/privacy` and re-applied on every boot.

| file | role |
| --- | --- |
| `privacy.sh` | builds the network path: Tor → wireproxy → Proton WireGuard, the nftables kill switch, DNS redirection, `verify`, `rotate` |
| `identity.sh` | makes the machine's own identifiers generic for the current boot |
| `browser.sh` | launches the browser through the layer with WebRTC and persistence removed |
| `check.sh` | runs every probe and prints PASS/FAIL, exit 0 only when all pass |
| `katzenpost.sh` | installs and runs the Katzenpost client through Tor (messaging only), and reports what it cannot do |
| `identity_mask.c` | preloaded object: rewrites `uname(2)` and redirects reads of `/proc/*/cgroup` |

## Path

```
agent / curl / browser
   └─ HTTP 127.0.0.1:8118 (privoxy) ──┐
   └─ SOCKS 127.0.0.1:9050 (tor)  ────┤
                                      └─ SOCKS 127.0.0.1:25344 (wireproxy, userspace WireGuard)
                                            └─ Proton endpoint 149.22.82.55:51820 → internet
DNS: every :53 query is dnat'ed to Tor's DNSPort 127.0.0.1:5353, so lookups ride the same path.
```

The kill switch is `nft` table `inet blackthorn`, output policy `drop`, allowing loopback, replies
to connections the machine did not open (the OpenHands control plane), and UDP to the WireGuard
endpoint only. If the tunnel dies, egress stops rather than falling back to the host network.

## Identifiers: local versus remote

Nothing below is sent to a website by the operating system. It becomes remote the moment an
application reads it and transmits it, which is why the browser is treated as the risky one.

| identifier | before | after | who can see it |
| --- | --- | --- | --- |
| hostname | `runtime-hspojcqzlyidpbhn-86b9df4c4f-r5c7k` (names cluster + deployment) | `sandbox-<8 hex>`, new each boot | local processes; leaks into some HTTP clients and logs |
| `/etc/machine-id` | image-wide constant, identical on every sandbox built from that image | 32 random hex, new each boot | local processes; the classic cross-session correlator |
| MAC | assigned by the runtime when the sandbox starts | left alone: changing it stopped egress for 60 s and did not recover (measured), so `BT_MAC_RANDOMIZE=1` is opt-in only | local processes and the local L2 segment; never sent to a website |
| clock / locale | already UTC, `C.UTF-8` | enforced UTC, `C.UTF-8`, exported to children | JS in a browser, HTTP headers |
| IPv6 | disabled at sysctl | enforced disabled, plus no route | nobody: no v6 egress exists |
| DMI serial, board serial, product UUID | empty strings in this runtime | unchanged (nothing to mask) | local only |
| TPM | absent (`/dev/tpm*` missing) | unchanged | nobody |
| disk serial | `nvme_card-pd` placeholder, not a real serial | unchanged | local only |
| public IP | datacentre address | Tor exit in a random country | every server you contact |
| browser | Chromium 156 with default profile | fixed UA, UTC, en-US, ephemeral profile, proxy-only, WebRTC candidates suppressed | every site you visit |

The two identifiers that a bind mount cannot reach are handled by `identity_mask.c`, which
`policy.sh` compiles and every agent command preloads through `identity.env`:

| identifier | how it is read | what the shim does |
| --- | --- | --- |
| kernel release | `uname(2)` syscall, never a file | returns `6.8.0-generic` / `#1 SMP` |
| hostname in `utsname` | `uname(2)` | returns `sandbox-<8 hex>` |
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
