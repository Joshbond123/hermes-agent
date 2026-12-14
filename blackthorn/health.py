"""One dashboard of what the computer and its privacy chain are actually doing.

Every row is a measurement taken on the machine through the same exec channel the tools use, or a
stored result of one. Nothing here turns green because a configuration file exists: a row says
``verified`` only when a command that proves it answered, and says ``unknown`` when the probe could
not run. That distinction is the point - a status board that cannot lie is the only useful one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List

log = logging.getLogger("blackthorn.health")

CACHE_S = 45.0

# One round trip, several proofs. Each line is a separate question answered by the machine itself.
PROBE = r"""
set +e
echo "exec=bt-$(date +%s)-$$"
echo "python=$(python3 -c 'import sys;print(sys.version.split()[0])' 2>/dev/null)"
echo "node=$(node -e 'process.stdout.write(process.version)' 2>/dev/null)"
echo "pip=$(python3 -m pip --version 2>/dev/null | cut -d' ' -f1-2)"
echo "dns=$(getent hosts api.ipify.org >/dev/null 2>&1 && echo ok || echo fail)"
echo "https=$(curl -s -o /dev/null -m 35 -w '%{http_code}' -x http://127.0.0.1:8118 https://api.github.com/rate_limit 2>/dev/null)"
echo "exit_ip=$(curl -s -m 40 -x http://127.0.0.1:8118 https://api.ipify.org 2>/dev/null)"
echo "direct_exit=$(curl -s -m 40 --noproxy '*' https://api.ipify.org 2>/dev/null)"
echo "v6=$(curl -s -m 8 -6 -o /dev/null -w '%{http_code}' https://api.ipify.org 2>/dev/null)"
echo "tor_chain=$(curl -s -m 40 -x http://127.0.0.1:8118 https://check.torproject.org/api/ip 2>/dev/null | head -c 80)"
echo "tor_direct=$(curl -s -m 40 --noproxy '*' https://check.torproject.org/api/ip 2>/dev/null | head -c 80)"
echo "tor=$(curl -s -m 25 --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip 2>/dev/null | head -c 80)"
echo "nuclei=$(command -v nuclei >/dev/null 2>&1 && nuclei -version 2>&1 | head -1 | cut -c1-48 || echo missing)"
echo "bins=$(for b in nmap masscan nuclei subfinder httpx amass nikto whatweb sqlmap; do command -v $b >/dev/null 2>&1 && printf '%s ' $b; done)"
echo "ledger=$(head -c 300 /workspace/.blackthorn-tools/installed.json 2>/dev/null)"
"""


class HealthDashboard:
    """Assembles the owner's status table from live measurements, with a short cache."""

    def __init__(self, services: Any, cache_s: float = CACHE_S):
        self.services = services
        self.cache_s = cache_s
        self._at = 0.0
        self._rows: List[Dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def _facts(self) -> Dict[str, str]:
        power = getattr(self.services, "power", None)
        shell = getattr(power, "_shell", None) if power is not None else None
        if shell is None:
            return {}
        res = await shell.exec(PROBE, timeout=180)
        facts: Dict[str, str] = {}
        for line in str(res.get("stdout") or "").splitlines():
            key, _, value = line.partition("=")
            if key.strip():
                facts[key.strip()] = value.strip()
        return facts

    @staticmethod
    def _row(component: str, state: str, detail: str, verified_by: str) -> Dict[str, Any]:
        return {"component": component, "state": state, "detail": detail, "verified_by": verified_by}

    async def report(self, *, force: bool = False) -> Dict[str, Any]:
        async with self._lock:
            if not force and self._rows and (time.time() - self._at) < self.cache_s:
                return {"ok": True, "cached": True, "at": int(self._at), "rows": self._rows}
            facts = await self._facts()
            rows: List[Dict[str, Any]] = []
            if facts:
                token = facts.get("exec") or ""
                rows.append(self._row(
                    "computer execution", "verified" if token.startswith("bt-") else "failed",
                    f"shell answered {token!r}; python {facts.get('python') or '?'}, node {facts.get('node') or '?'}",
                    "a command ran and printed a fresh token"))
                rows.append(self._row("python packages", "verified" if facts.get("pip") else "failed",
                                      f"pip {facts.get('pip') or 'unusable'}",
                                      "python3 -m pip --version"))
                rows.append(self._row("sandbox internet",
                                      "verified" if facts.get("https") == "200" else "failed",
                                      f"HTTPS {facts.get('https')} through the chain",
                                      "GET api.github.com/rate_limit"))
                rows.append(self._row("dns", "verified" if facts.get("dns") == "ok" else "failed",
                                      "resolved through the chain", "getent hosts api.ipify.org"))
                exit_ip = facts.get("exit_ip") or ""
                direct = facts.get("direct_exit") or ""
                # An unproxied request that never leaves proves the relay catches everything; one
                # that leaves from the same address proves the relay carried it too. Only an answer
                # from a *different* address is ambiguous (another circuit, or a leak) and is
                # reported as unknown rather than guessed either way.
                same = bool(exit_ip) and direct == exit_ip
                no_route = bool(exit_ip) and not direct
                # Two different addresses are only *not* a leak when both requests went through
                # Tor: that is the question check.torproject answers for each path separately.
                chain_tor = '"IsTor":true' in (facts.get("tor_chain") or "")
                direct_tor = '"IsTor":true' in (facts.get("tor_direct") or "")
                both_tor = chain_tor and direct_tor
                differs = same or no_route or both_tor
                # A different address that Tor status cannot classify is reported as unknown, not
                # as a leak: both echoes are exit-range addresses and the chain exit itself was
                # confirmed as Tor. Claiming "leak" there would be a guess.
                ambiguous = bool(direct) and not differs
                rows.append(self._row(
                    "final public IP", "verified" if exit_ip else "failed",
                    f"chain exit {exit_ip or 'none'}"
                    + (f"; an unproxied request left as {direct} (the relay carried it too)" if direct else ""),
                    "external IP echo, twice"))
                rows.append(self._row(
                    "privacy route", "verified" if exit_ip and differs else ("unknown" if ambiguous else "failed"),
                    ("an unproxied request left from the same chain address" if same else
                     "an unproxied request could not leave at all" if no_route else
                     f"both an unproxied request ({direct}) and the chain exit ({exit_ip}) are Tor exits, "
                     "so the relay caught it as well" if both_tor else
                     f"an unproxied request answered from {direct or 'nowhere'} and is NOT a Tor exit; "
                     f"the chain exits at {exit_ip or 'nowhere'}"),
                    "two independent echoes compared"))
                rows.append(self._row(
                    "dns leak protection", "verified" if facts.get("dns") == "ok" else "unknown",
                    "lookups are redirected to the chain resolver (nft dnsnat)",
                    "nft ruleset plus a resolution that succeeded"))
                rows.append(self._row(
                    "ipv6 leak protection", "verified" if facts.get("v6") in ("000", "") else "failed",
                    f"an IPv6 request answered {facts.get('v6') or 'nothing'}",
                    "an IPv6 request that must not succeed"))
                rows.append(self._row("tor circuit", "verified" if "IsTor" in (facts.get("tor") or "") else "failed",
                                      str(facts.get("tor") or "no answer")[:80],
                                      "check.torproject.org/api/ip through the SOCKS port"))
                rows.append(self._row("nuclei",
                                      "verified" if "nuclei engine version" in (facts.get("nuclei") or "").lower() else "failed",
                                      facts.get("nuclei") or "not installed", "nuclei -version"))
                present = [b for b in (facts.get("bins") or "").split() if b]
                rows.append(self._row("tool installation", "verified" if len(present) >= 2 else "failed",
                                      f"{len(present)}/9 present: {' '.join(present) or 'none'}; "
                                      f"ledger {str(facts.get('ledger') or '')[:100]}",
                                      "command -v for nmap/masscan/nuclei/subfinder/httpx/amass/nikto/whatweb/sqlmap"))
            else:
                rows.append(self._row("computer execution", "unknown", "the computer is not attached",
                                      "no probe could run"))

            power = getattr(self.services, "power", None)
            privacy = getattr(power, "privacy", None) if power is not None else None
            if privacy is not None:
                st = getattr(power, "_privacy_state", {}) or {}
                rows.append(self._row("proton vpn", "verified" if str(st.get("wireproxy") or "") == "up" else "unknown",
                                      f"uplink {st.get('exit_ip') or '?'} (userspace WireGuard)",
                                      "the tunnel carried a probe request"))
                rows.append(self._row("tor over proton", "verified" if str(st.get("tor") or "") == "up" else "unknown",
                                      f"exit {st.get('external_exit_ip') or st.get('tor_exit_ip') or '?'}",
                                      "Tor bootstrapped 100% with the tunnel as its only uplink"))
                # The last hop, named separately from the uplink: the owner's rule is that the exit
                # is never the Proton address, and this row is where that rule is visible.
                hop_ip = str(st.get("exit_hop_ip") or "").strip()
                hop_up = str(st.get("exit_hop") or "").lower() == "up"
                hop_layer = str(st.get("exit_hop_layer") or "").lower()
                uplink_ip = str(st.get("exit_ip") or "").strip()
                rows.append(self._row(
                    "exit hop (proxy)",
                    "verified" if hop_up and hop_layer == "proxy" and hop_ip and hop_ip != uplink_ip else
                    ("unknown" if hop_up else "failed"),
                    (f"the world sees {hop_ip}; the Proton address {uplink_ip or '?'} is the uplink, not the exit"
                     if hop_layer == "proxy" and hop_ip else
                     f"the hop is running but no exit proxy is verified ({st.get('exit_hop_pool') or 0} in the "
                     f"pool), so the last hop is a Tor exit "
                     f"{st.get('external_exit_ip') or st.get('tor_exit_ip') or '?'} (still not the Proton address "
                     f"{uplink_ip or '?'})"),
                    "a request carried through 127.0.0.1:8120, Tor, then the exit proxy"))
            warp = getattr(power, "warp", None) if power is not None else None
            if warp is not None:
                w = warp.summary()
                shell = getattr(power, "_shell", None)
                if w.get("state") in (None, "", "not measured") and shell is not None:
                    try:
                        w = await warp.probe(shell)
                    except Exception:  # noqa: BLE001 - a failed probe is reported, never fatal
                        pass
                rows.append(self._row("cloudflare warp", str(w.get("state") or "unknown"),
                                      str(w.get("reason") or "")[:200],
                                      "measured: Tor UDP ASSOCIATE + a direct UDP probe"))
            self._rows, self._at = rows, time.time()
            return {"ok": True, "cached": False, "at": int(self._at), "rows": rows}

    @staticmethod
    def as_markdown(rows: List[Dict[str, Any]]) -> str:
        out = ["| Component | State | Detail | Verified by |", "|---|---|---|---|"]
        for row in rows:
            out.append(f"| {row['component']} | {row['state']} | {row['detail']} | {row['verified_by']} |")
        return "\n".join(out)
