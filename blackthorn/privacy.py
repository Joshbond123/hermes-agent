"""Persistent privacy architecture applied to every OpenHands sandbox.

The manager is the Python side of ``computer_assets/privacy/privacy.sh``: it ships the script and the
WireGuard profile to the sandbox (over the same exec channel the tools use), runs ``apply`` under
``sudo`` on every boot, and reads back the measured state. The script itself does the work; this
module exists so the app can decide *when* to (re)apply and so the API can report something honest.

What is actually protected, and what is not, is written down in ``PRIVACY.md``. The short version:

* remote sites see the Proton exit (VPN mode) or a Tor exit (default ``vpn+tor``) — never the
  sandbox's own address;
* DNS is answered inside the tunnel (Tor's DNSPort when Tor is on, Proton's resolver otherwise);
* IPv6 has no route on this image and the kill switch drops it anyway;
* the kill switch is an nftables ``drop`` policy that keeps holding when the tunnel process dies;
* hardware identifiers (DMI UUIDs, disk serials, machine-id) remain readable *locally*; they are not
  sent to websites, and this layer does not pretend to rewrite them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("blackthorn.privacy")

ASSET_DIR = Path(__file__).resolve().parent / "computer_assets" / "privacy"
REMOTE_DIR = "/workspace/privacy"
REMOTE_SCRIPT = f"{REMOTE_DIR}/privacy.sh"
# One start of one container: the host's boot id and the start time of the container's first process.
# privacy.sh writes the same text (``boot_id``) into every report it makes.
BOOT_ID_CMD = ('echo "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown).'
               '$(sed \'s/.*) //\' /proc/1/stat 2>/dev/null | cut -d" " -f20)"')
MODES = ("vpn", "vpn+tor")
# Tor is the exit by default: every outbound connection from the computer leaves through a Tor
# circuit, carried over the Proton tunnel (vpn+tor), so the exit a site sees is a Tor exit and the
# path to it is a VPN rather than the sandbox's own address. ``vpn`` remains one setting away for a
# site that refuses Tor exits; ``BLACKTHORN_PRIVACY_MODE`` overrides this on a deployment.
DEFAULT_MODE = "vpn+tor"


def _int(value: Any, default: int = 0) -> int:
    """First integer in a probe value.

    ``grep -c`` and ``pgrep -c`` print ``0`` *and* exit non-zero, so a shell that appends
    ``|| echo 0`` produces ``"0 0"``; a missing tool produces an empty string. Neither may
    turn a status report into an exception: the report runs right after the layer is applied,
    and a raise there used to make the application believe the apply itself had failed.
    """
    try:
        return int(str(value).split()[0])
    except (ValueError, IndexError, TypeError, AttributeError):
        return default


# How long a freshly applied layer is given to come up before its leak probe is taken as failed.
# WireGuard must handshake and Tor must bootstrap on a cold machine before the exit path and the
# resolver answer (measured: about 30 s, longer on a slow bootstrap).
SETTLE_SECONDS = float(os.environ.get("BLACKTHORN_PRIVACY_SETTLE_SECONDS") or 150)
VERIFY_REUSE_SECONDS = 30.0


class PrivacyError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class PrivacyManager:
    """Owns the privacy layer of one computer (upload, apply, report, switch mode)."""

    def __init__(self, *, store: Any = None, mode: str = DEFAULT_MODE, kill_switch: bool = True,
                 proton_private_key: str = "", proton_peer_public_key: str = "", proton_endpoint: str = "",
                 proton_address: str = "10.2.0.2/32", proton_dns: str = "10.2.0.1",
                 exclude_nodes: str = "{us}", exit_proxies: str = "", remote_dir: str = REMOTE_DIR,
                 verify_ttl: int = 1800):
        # One apply/verify at a time; a fresh passing result is reused by later callers.
        self._lock = asyncio.Lock()
        # One liveness check (and one repair) at a time; callers that waited reuse its answer.
        self._check_lock = asyncio.Lock()
        self._last_check: Dict[str, Any] = {}
        self._last_check_at = 0.0
        # Set when the running daemons are older than the scripts that were just uploaded.
        self._scripts_changed = False
        self._applied_at = 0.0
        self._applied: Dict[str, Any] = {}
        self.store = store
        self.mode = mode if mode in MODES else "vpn"
        self.kill_switch = bool(kill_switch)
        # A verification older than this no longer counts: the tunnel can die silently and a stale
        # "passed" must not keep the computer available.
        self.verify_ttl = max(120, int(verify_ttl))
        self.profile = {
            "BT_PROTON_PRIVATE_KEY": (proton_private_key or "").strip(),
            "BT_PROTON_PEER_PUBLIC_KEY": (proton_peer_public_key or "").strip(),
            "BT_PROTON_ENDPOINT": (proton_endpoint or "").strip(),
            "BT_PROTON_ADDRESS": (proton_address or "").strip(),
            "BT_PROTON_DNS": (proton_dns or "").strip(),
            "BT_EXCLUDE_NODES": (exclude_nodes or "").strip() or "{us}",
            "BT_EXIT_PROXIES": (exit_proxies or "").strip(),
        }
        self.remote_dir = remote_dir.rstrip("/")
        self._script_sha: Dict[str, str] = {}
        self._applied: Dict[str, Any] = {}

    # ------------------------------------------------------------------ config
    @property
    def configured(self) -> bool:
        return bool(self.profile["BT_PROTON_PRIVATE_KEY"] and self.profile["BT_PROTON_PEER_PUBLIC_KEY"]
                    and self.profile["BT_PROTON_ENDPOINT"])

    # WireGuard keys are 32 bytes, base64-encoded (44 characters, '=' padded).
    _KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42}[A-Za-z0-9+/=]{2}$")
    _ENDPOINT_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):([0-9]{1,5})$")

    def profile_problems(self) -> List[str]:
        """Why this profile could never complete a handshake, in plain words.

        Presence is not validity: a truncated key or an endpoint without a port passes the
        ``configured`` check, after which the tunnel fails for minutes with no explanation. The
        problems are reported before anything is applied, and nothing about the key is repeated.
        """
        problems: List[str] = []
        if not self.configured:
            return ["no Proton WireGuard profile configured (private key, peer public key and endpoint are required)"]
        key = self.profile["BT_PROTON_PRIVATE_KEY"]
        peer = self.profile["BT_PROTON_PEER_PUBLIC_KEY"]
        endpoint = self.profile["BT_PROTON_ENDPOINT"]
        address = self.profile["BT_PROTON_ADDRESS"] or "10.2.0.2/32"
        dns = self.profile["BT_PROTON_DNS"] or "10.2.0.1"
        if not self._KEY_RE.match(key):
            problems.append("the private key is not a 44-character WireGuard key")
        if not self._KEY_RE.match(peer):
            problems.append("the peer public key is not a 44-character WireGuard key")
        if key and key == peer:
            problems.append("the private key and the peer public key are the same value")
        match = self._ENDPOINT_RE.match(endpoint)
        if not match:
            problems.append("the endpoint must be host:port (for example 149.22.82.55:51820)")
        elif not 1 <= int(match.group(1)) <= 65535:
            problems.append("the endpoint port is outside 1-65535")
        try:
            # Proton writes an IPv4 and an IPv6 address on one line; the tunnel uses the first.
            ipaddress.ip_network(address.split(",")[0].strip(), strict=False)
        except ValueError:
            problems.append("the tunnel address must be a CIDR such as 10.2.0.2/32")
        try:
            ipaddress.ip_address(dns.split(",")[0].strip())
        except ValueError:
            problems.append("the tunnel DNS server must be an IP address")
        return problems

    @property
    def valid(self) -> bool:
        return not self.profile_problems()

    def summary(self) -> Dict[str, Any]:
        """What the API may say out loud: never the key, only whether one is set."""
        return {"configured": self.configured, "valid": self.valid, "problems": self.profile_problems(),
                "mode": self.mode, "kill_switch": self.kill_switch,
                "endpoint": self.profile["BT_PROTON_ENDPOINT"], "profile": "proton-wireguard",
                "private_key_set": bool(self.profile["BT_PROTON_PRIVATE_KEY"]),
                "profile_id": self.profile_id()}

    def profile_id(self) -> str:
        """Fingerprint of the profile this app would apply. No secret is included, only a hash.

        The machine reports the same fingerprint for the profile it is actually running, so a
        changed endpoint, key, address or mode cannot inherit an old verification.
        """
        addr = (self.profile["BT_PROTON_ADDRESS"] or "10.2.0.2/32").split(",")[0].strip()
        dns = (self.profile["BT_PROTON_DNS"] or "10.2.0.1").split(",")[0].strip()
        raw = "|".join([self.profile["BT_PROTON_ENDPOINT"].strip(),
                        self.profile["BT_PROTON_PEER_PUBLIC_KEY"].strip(),
                        addr, dns, self.mode, "1" if self.kill_switch else "0"])
        return hashlib.sha256(raw.encode()).hexdigest()

    # --------------------------------------------------------------- transport
    @staticmethod
    async def _put(shell: Any, path: str, text: str, *, mode: int = 0o644) -> None:
        """Write a file atomically and prove its bytes before replacing the target.

        Concurrent attaches used one shared /tmp/btput.b64. One upload could truncate another
        upload's staging file, and ``base64 -d`` of an empty file succeeds while writing an empty
        target. That is how every privacy script became 0 bytes. Each upload now has its own temp
        file, and the decoded file is size/hash-checked before an atomic rename.
        """
        raw = text.encode()
        data = base64.b64encode(raw).decode()
        digest = hashlib.sha256(raw).hexdigest()
        token = secrets.token_hex(8)
        tmp = f"/tmp/btput-{token}.b64"
        staged = f"{path}.btput-{token}"
        await shell.exec(f"mkdir -p {os.path.dirname(path)} && : > {tmp}", timeout=60)
        for start in range(0, len(data), 32_000):
            res = await shell.exec(f"printf %s {data[start:start + 32_000]} >> {tmp}", timeout=60)
            if res.get("exit_code") != 0:
                raise PrivacyError("upload_failed", f"could not transfer {path}")
        res = await shell.exec(
            f"base64 -d {tmp} > {staged} && chmod {mode:o} {staged} && "
            f"test \"$(wc -c < {staged})\" = {len(raw)} && "
            f"test \"$(sha256sum {staged} | cut -d' ' -f1)\" = {digest} && "
            f"mv {staged} {path} && rm -f {tmp}",
            timeout=120)
        if res.get("exit_code") != 0:
            await shell.exec(f"rm -f {staged} {tmp}", timeout=30)
            raise PrivacyError("upload_failed", f"could not write {path}: {str(res.get('output'))[:160]}")

    async def _ship(self, shell: Any) -> None:
        """Copy the layer's scripts onto the machine, once per boot, verified by digest.

        ``check.sh`` rides along so the machine can prove its own state from a terminal without
        asking the control plane.
        """
        names = ("privacy.sh", "check.sh", "identity.sh", "browser.sh", "katzenpost.sh", "policy.sh", "tunnel_proxy.py",
                 "exit_hop.py", "tor_guard.py", "dns_relay.py", "identity_mask.c", "README.md")
        # The machine is asked once for everything it has. One question per file, on every policy
        # check, was ten round trips before each network tool could run.
        remote = await self._remote_digests(shell, names + ("profile.env",))
        for name in names:
            script = (ASSET_DIR / name).read_text()
            if not script.strip():
                raise PrivacyError("empty_asset", f"the packaged privacy asset {name} is empty")
            digest = hashlib.sha256(script.encode()).hexdigest()
            path = f"{self.remote_dir}/{name}"
            # The digest cache lives in this process, but the file lives on a sandbox that may have
            # rebooted, been replaced, or been truncated by a previous failed upload. Check the
            # remote digest before trusting the cache.
            if remote.get(name) == digest:
                self._script_sha[name] = digest
                continue
            mode = 0o644 if name.endswith((".md", ".c")) else 0o755
            await self._put(shell, path, script, mode=mode)
            self._script_sha[name] = digest
            if name in ("privacy.sh", "exit_hop.py", "tunnel_proxy.py", "dns_relay.py"):
                self._scripts_changed = True
        profile = dict(self.profile)
        profile["BT_MODE"] = self.mode
        profile["BT_KILL_SWITCH"] = "1" if self.kill_switch else "0"
        body = "# sandbox config; 0600 so no secret is ever on a command line\n" + "".join(
            f"export {k}={json.dumps(v)}\n" for k, v in profile.items())
        if remote.get("profile.env") != hashlib.sha256(body.encode()).hexdigest():
            await self._put(shell, f"{self.remote_dir}/profile.env", body, mode=0o600)

    async def _remote_digests(self, shell: Any, names: Any) -> Dict[str, str]:
        """``{file name: sha256}`` of what the machine has now; an unreadable file is simply absent."""
        paths = " ".join(f"{self.remote_dir}/{name}" for name in names)
        try:
            # The profile belongs to root after an apply, so the question is asked as root.
            res = await shell.exec(f"sudo -n sha256sum {paths} 2>/dev/null", timeout=30)
        except Exception:  # noqa: BLE001 - nothing known means everything is uploaded
            return {}
        out: Dict[str, str] = {}
        for line in str(res.get("stdout") or "").splitlines():
            digest, _, path = line.strip().partition(" ")
            if len(digest) == 64 and path.strip():
                out[os.path.basename(path.strip().lstrip("*"))] = digest
        return out

    async def _run(self, shell: Any, *args: str, timeout: float = 300) -> Dict[str, Any]:
        cmd = f"sudo -n bash {self.remote_dir}/privacy.sh " + " ".join(args)
        res = await shell.exec(cmd, timeout=timeout)
        out = str(res.get("stdout") or "")
        return {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code"), "output": out,
                "error": str(res.get("stderr") or "")[:400]}

    # ---------------------------------------------------------------- commands
    async def ensure(self, shell: Any) -> Dict[str, Any]:
        """Make the privacy layer live on this boot. Idempotent; safe to call on every attach.

        One apply at a time. A second caller (a tool or a status poll that arrives while the
        computer is starting) waits for the apply in progress and reuses its result while that is
        fresh, instead of restarting the tunnel underneath it and verifying a layer being restarted.
        """
        async with self._lock:
            if (self._applied or {}).get("ready") and time.monotonic() - self._applied_at < VERIFY_REUSE_SECONDS:
                return dict(self._applied, reused=True)
            state = await self._ensure(shell)
            self._applied = state
            self._applied_at = time.monotonic()
            return state

    async def _ensure(self, shell: Any) -> Dict[str, Any]:
        """Apply and verify the layer; the caller holds the manager's lock."""
        # The scripts are the policy, not the credentials: they ship even when this deployment has
        # no Proton profile, because a missing key must never leave a machine unhardened.
        await self._ship(shell)
        problems = self.profile_problems()
        if problems:
            # A profile that cannot handshake is reported before anything is applied. The machine
            # still gets the safe state (local work only, no egress) and the exact reasons, so the
            # owner can fix the profile instead of watching a tunnel fail for minutes.
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/policy.sh apply", timeout=240)
            state = await self.policy(shell)
            state["mode"] = self.mode if self.configured else "none"
            state["applied"] = False
            state["verified"] = False
            state["ready"] = False
            state["profile"] = self.summary()
            state["apply"] = {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code")}
            state["error"] = ("the Proton WireGuard profile is invalid: " + "; ".join(problems)
                              if self.configured else problems[0] + "; the network layer is not applied")
            try:
                state["quarantine"] = await self.quarantine(shell)
            except Exception as exc:  # noqa: BLE001 - report it; the caller still refuses egress
                state["quarantine"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            self._applied = state
            return state
        if not self.configured:
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/policy.sh apply", timeout=240)
            state = await self.policy(shell)
            state["mode"] = "none"
            state["applied"] = False
            state["verified"] = False
            state["ready"] = False
            state["apply"] = {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code")}
            state["error"] = "no Proton WireGuard profile configured; the network layer is not applied"
            # Even without a tunnel there is a safe state: local work stays available, external
            # packets are dropped. Never leave a machine unhardened just because a key is absent.
            try:
                state["quarantine"] = await self.quarantine(shell)
            except Exception as exc:  # noqa: BLE001 - report it; the caller still refuses egress
                state["quarantine"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            self._applied = state
            return state
        # The script persists the mode inside the sandbox, and a plain apply inherits it. A
        # deployment that changed BLACKTHORN_PRIVACY_MODE (say, to make Tor the exit) must say so
        # explicitly, or an existing sandbox keeps the previous exit for ever.
        persisted = ""
        try:
            reported = await self.status(shell)
            persisted = str(reported.get("mode") or "")
        except Exception:  # noqa: BLE001 - an unreadable report just means "apply and see"
            persisted = ""
        res = await self._run(shell, "apply", timeout=720)
        self._scripts_changed = False
        if persisted in MODES and persisted != self.mode:
            switched = await self._run(shell, "mode", self.mode, timeout=420)
            if switched.get("ok"):
                res = switched
        # Applying is not proving. Run the leak probes and require a passing verdict for *this*
        # boot before the layer may be reported as ready; a failed probe leaves the computer blocked.
        verification: Dict[str, Any] = {}
        # A freshly applied tunnel needs time before its exit path, and the Tor resolver behind
        # it, answer: WireGuard must handshake and Tor must bootstrap on a cold machine (measured:
        # about 30 s, sometimes longer). Three quick probes used to give up while it was still
        # coming up, which left a healthy computer blocked and made the next call restart the
        # tunnel. The probe is repeated while the layer is this young; only a passing probe makes
        # the gate ready, and a layer that never comes up still fails, with the probe's last reason.
        verification = await self._verify_while_settling(shell)
        try:
            state = await self.status(shell)
        except Exception as exc:  # noqa: BLE001 - the apply result is the truth, not the report
            state = {"ok": bool(res["ok"]), "applied": bool(res["ok"]), "mode": self.mode,
                     "report_error": type(exc).__name__}
        state["apply"] = {"ok": res["ok"], "exit_code": res["exit_code"]}
        state["verify"] = {k: verification.get(k) for k in
                           ("ok", "passed", "leak", "failed", "direct_egress", "vpn_exit_ip", "tor_exit_ip", "tor_confirmed",
                            "dns_resolver_ip", "dns_tunneled", "ipv6_egress", "kill_switch",
                            "kill_switch_failover", "webrtc", "error")}
        state["verified"] = bool(verification.get("ok"))
        # A stale status.json must not outvote this apply or this probe: ready means the apply
        # succeeded, the leak probe passed, and the machine still matches its security policy.
        state["ready"] = bool(state.get("ready")) and bool(res.get("ok")) and bool(verification.get("ok"))
        if not res["ok"]:
            state["error"] = (res.get("error") or res.get("output") or "")[:300]
        elif not state["ready"]:
            if verification.get("passed") and verification.get("same_profile") is False:
                state["error"] = ("the privacy proof belongs to a different profile; "
                                  "the layer must be re-applied")
            elif not verification.get("ok"):
                state["error"] = ("the layer applied but the leak probe did not pass on this boot; "
                                  "the computer stays blocked"
                                  + (f" ({str(verification.get('error'))[:200]})" if verification.get("error") else ""))
            else:
                state["error"] = "the layer is applied but not yet verified"
        self._applied = state
        return state

    async def _verify_while_settling(self, shell: Any, budget: Optional[float] = None) -> Dict[str, Any]:
        """Repeat the leak probe until it passes or the settle budget is spent; returns the last one."""
        budget = SETTLE_SECONDS if budget is None else budget
        started, verification, attempt = time.monotonic(), {}, 0
        while True:
            attempt += 1
            try:
                verification = await self.verify(shell)
            except Exception as exc:  # noqa: BLE001 - a failed probe is a failed gate, not a crash
                verification = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            verification["attempts"] = attempt
            if verification.get("ok"):
                if attempt > 1:
                    log.info("privacy probe passed on attempt %d (%.0fs after apply)", attempt, time.monotonic() - started)
                return verification
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                log.warning("privacy probe did not pass within %.0fs: %s", budget,
                            str(verification.get("error") or "probe failed")[:160])
                return verification
            await asyncio.sleep(min(20.0, max(4.0, 6.0 + 3.0 * attempt)))

    async def enforce(self, shell: Any) -> Dict[str, Any]:
        """The gate the computer must pass before it may be used.

        Returns ``{"ok": bool, "state": <status>, "reason": str}``. It never returns ``ok`` without a
        fresh, passing probe for this boot; when there is none it makes one recovery attempt
        (apply + verify) and reports what it measured either way.
        """
        try:
            state = await self.status(shell)
        except Exception as exc:  # noqa: BLE001 - an unreadable state is a closed gate
            return {"ok": False, "reason": f"privacy status unreadable: {type(exc).__name__}", "state": {}}
        # A status file records the last apply; it cannot prove the tunnel is still carrying
        # traffic. Probe before trusting it, so a killed or hung tunnel closes the gate now
        # instead of waiting for the next watchdog tick. One slow answer is repaired and measured
        # again first (see ``check``): a full recovery takes minutes, and the machine has no network
        # for all of them.
        probe = await self.check(shell)
        if not probe.get("ok"):
            state["ready"] = False
            state["error"] = f"privacy probe failed: {probe.get('detail') or 'no detail'}"
            reason = state["error"]
        elif state.get("ready"):
            # A status file can say ready after a later policy change; check the live policy before
            # honouring it, and fall through to recovery when it has drifted.
            try:
                policy_state = await self.policy(shell)
            except Exception as exc:  # noqa: BLE001 - an unreadable policy is a closed gate
                policy_state = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            if policy_state.get("ok"):
                if self._scripts_changed:
                    # A deploy brought newer scripts. The daemons still run the old ones, and a
                    # healthy layer is never re-applied, so they would for the rest of the boot.
                    self._scripts_changed = False
                    await self.repair(shell)
                return {"ok": True, "reason": "verified", "state": state}
            state["ready"] = False
            reason = "security policy drift: " + str(policy_state.get("drift") or policy_state.get("error") or "verify failed")
        else:
            reason = state.get("error") or "the privacy layer is not verified"
        # A live layer whose proof merely expired needs a fresh probe, not a restart of the tunnel.
        # A layer whose processes or kernel rule are gone is rebuilt, not measured: the leak test waits
        # minutes for a tunnel that nobody is starting, and it holds the lock the rebuild needs.
        dead = any(sign in str(probe.get("detail") or "") for sign in ("kill switch absent", "another boot"))
        if state.get("applied") and state.get("ok") and not state.get("verified") and not dead \
                and state.get("profile_matches", True):
            try:
                # A layer applied moments ago may still be coming up: give it the settle window
                # before concluding anything, and never restart a tunnel that is still bootstrapping.
                age = time.time() - float(state.get("applied_at") or 0)
                verification = await self._verify_while_settling(shell, max(0.0, SETTLE_SECONDS - age) or 1.0)
                state = await self.status(shell)
                if state.get("ready"):
                    return {"ok": True, "reason": "re-verified", "state": state}
                reason = verification.get("error") or reason
            except Exception as exc:  # noqa: BLE001 - fall through to a full recovery
                reason = f"{type(exc).__name__}: {str(exc)[:160]}"
        try:
            # Recovery goes through the public ``ensure``: an apply that is already in progress is
            # waited for and its fresh result reused, never restarted beside the first one.
            state = await self.ensure(shell)
        except Exception as exc:  # noqa: BLE001 - recovery failure is still a closed gate
            return {"ok": False, "reason": f"privacy recovery failed: {type(exc).__name__}: {str(exc)[:160]}",
                    "state": state}
        if state.get("ready"):
            return {"ok": True, "reason": "recovered and verified", "state": state}
        return {"ok": False, "reason": state.get("error") or reason, "state": state}

    # What a probe can find that must close the gate at once. Everything else it reports is an answer
    # that did not come: the kernel still drops whatever does not go through the tunnel, so waiting
    # for a repair leaks nothing, while closing the gate takes the machine's network away.
    HARD_FAILURES = ("kill switch absent", "another boot", "quarantined")

    async def check(self, shell: Any) -> Dict[str, Any]:
        """Is the chain usable, after giving it one chance to be repaired?

        The probe crosses four networks and ends at a free public proxy. A single slow answer used to
        close the gate: the next command then ran in a namespace without a network, the layer was
        re-applied, and the agent reported "the sandbox has no internet" over a chain that answered
        the very next request.
        """
        asked = time.monotonic()
        async with self._check_lock:
            if self._last_check.get("ok") and self._last_check_at > asked:
                return dict(self._last_check)          # measured while this caller was waiting
            result = await self.probe(shell)
            if not result.get("ok"):
                detail = str(result.get("detail") or "")
                if not any(hard in detail for hard in self.HARD_FAILURES):
                    log.info("privacy probe: %s; repairing the broken link", detail[:160] or "no detail")
                    fixed = await self.repair(shell)
                    if fixed.get("ok"):
                        log.info("privacy chain repaired without closing the gate")
                        result = {**fixed, "repaired": True}
            self._last_check, self._last_check_at = result, time.monotonic()
            return dict(result)

    async def repair(self, shell: Any) -> Dict[str, Any]:
        """Restart the one link that is broken; never a re-apply, never a leak test."""
        try:
            res = await self._run(shell, "repair", timeout=420)
        except Exception as exc:  # noqa: BLE001 - a repair that cannot run changes nothing
            return {"ok": False, "detail": f"repair could not run: {type(exc).__name__}"}
        if not res.get("ok"):
            lines = [x for x in str(res.get("output") or "").splitlines() if x.strip() and not x.startswith("[")]
            return {"ok": False, "detail": (lines[-1] if lines else "repair did not restore the chain")[:200]}
        return await self._carries(shell)

    async def probe(self, shell: Any) -> Dict[str, Any]:
        """Is the chain *carrying traffic* right now? Sockets alone are not the answer.

        This used to be sockets and the kernel rule only, and that is the bug the owner kept hitting:
        the browser controller reported "the HTTP proxy on 127.0.0.1:8118 is listening but would not
        open a test tunnel", the watchdog saw a listening port, called the layer healthy, and every
        command went on failing with *exit 6 / exit 7 / network unreachable* until a human noticed.
        A listening socket with a dead tunnel is exactly the state that must trigger a re-apply, so
        the probe now also asks the chain to carry one small request.
        """
        try:
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/privacy.sh probe", timeout=180)
        except Exception as exc:  # noqa: BLE001 - a watchdog must not die on one failed exec
            return {"ok": False, "detail": type(exc).__name__}
        if res.get("exit_code") != 0:
            return {"ok": False, "detail": str(res.get("stdout") or "").strip()[:200] or "probe failed"}
        return await self._carries(shell)

    async def _carries(self, shell: Any) -> Dict[str, Any]:
        """Send one small request the way the agent's own commands do, with more than one chance.

        The proxy is the one ``proxy.env`` names (8118 in vpn+tor, the tunnel's own in vpn), because
        that is what a command uses. Two hosts and three tries: a slow circuit is not a dead tunnel.
        """
        cmd = (
            f"px=$(sed -n 's/^export HTTP_PROXY=//p' {self.remote_dir}/proxy.env 2>/dev/null | head -1); "
            "px=${px:-http://127.0.0.1:8118}; "
            "for t in 12 20 25; do for u in https://api.ipify.org https://icanhazip.com; do "
            "a=$(curl -q -s -m $t -x \"$px\" $u 2>/dev/null | tr -d '[:space:]' | head -c 60); "
            "case \"$a\" in *[0-9].*[0-9]*|*:*:*) echo \"$a\"; exit 0;; esac; done; done; exit 1")
        try:
            carried = await shell.exec(cmd, timeout=130)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"the tunnel test could not run: {type(exc).__name__}"}
        answer = str(carried.get("stdout") or "").strip()
        if not answer:
            return {"ok": False,
                    "detail": ("the proxies are listening but no request passed through them "
                               "(the tunnel is dead)")}
        return {"ok": True, "detail": f"carried a request; the world answers {answer[:60]}"}

    async def _hop_state(self, shell: Any) -> Dict[str, Any]:
        """What the last hop is right now: listening, how many exits verified, which one it will use."""
        try:
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/privacy.sh hop", timeout=45)
        except Exception:  # noqa: BLE001 - a status read must never fail because the hop is missing
            return {}
        if res.get("exit_code") != 0:
            return {}
        try:
            out = json.loads(str(res.get("stdout") or "").strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            return {}
        return out if isinstance(out, dict) else {}

    async def _read_json(self, shell: Any, name: str) -> Dict[str, Any]:
        """Read one report file, as the agent user and then as root.

        ``apply`` runs under sudo, so a file it publishes can briefly belong to root; the panel must
        still show the measured state instead of "not applied".
        """
        for prefix in ("", "sudo -n "):
            try:
                res = await shell.exec(f"{prefix}cat {self.remote_dir}/{name} 2>/dev/null", timeout=30)
                text = str(res.get("stdout") or "").strip()
                if text:
                    return json.loads(text)
            except Exception:  # noqa: BLE001 - try the next reader, never fail the report
                continue
        return {}

    STATUS_VOCAB = ("VERIFIED", "ACTIVE", "FAILED", "BLOCKED", "NOT SUPPORTED", "NOT VERIFIED")

    async def _facts(self, shell: Any) -> Dict[str, str]:
        """One cheap exec for the facts the component table needs that status.json does not carry."""
        cmd = (
            "echo ipv6=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo ?); "
            f"echo katzenpost=$(pgrep -c -x kpclientd 2>/dev/null || true); "
            f"echo bridges=$(sudo -n grep -c '^UseBridges 1' {self.remote_dir}/torrc 2>/dev/null || true)"
        )
        try:
            res = await shell.exec(cmd, timeout=30)
        except Exception:  # noqa: BLE001 - a status read must not fail on a probe
            return {}
        out: Dict[str, str] = {}
        for line in str(res.get("stdout") or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    @staticmethod
    def _dns_verdict(data: Dict[str, Any]) -> tuple:
        """What the watchdog measured, not the address the status file always names.

        A lookup that got no answer is not a leak and not a broken resolver: the redirect still sends
        every lookup into Tor, and the next one is usually answered. It is said as what it is.
        """
        watch = data.get("watchdog") or {}
        if watch.get("fresh") and watch.get("same_boot"):
            if watch.get("dns_local") is not True:
                return "FAILED", "lookups are not redirected to the local resolver; the watchdog is repairing it"
            if watch.get("dns_resolves") is not True:
                return "NOT VERIFIED", "lookups stay inside Tor, but the last test lookup was not answered; it is repeated every minute"
            relay = str(data.get("dns_relay") or "").lower() == "up"
            return "VERIFIED", "answered through Tor" + (", all record types" if relay else "; addresses only, no MX or TXT")
        if str(data.get("dns") or "").startswith("127."):
            return "VERIFIED", f"resolver {data['dns']}"
        return "FAILED", "no local resolver is configured"

    def _components(self, data: Dict[str, Any], facts: Dict[str, str]) -> List[Dict[str, str]]:
        """Per-component verdicts, from measurements only. Nothing here is asserted without a source."""
        up = lambda k: str(data.get(k) or "").lower() == "up"  # noqa: E731
        vpn = "VERIFIED" if up("wireproxy") and data.get("exit_ip") else "FAILED"
        role = str(data.get("tor_role") or ("exit" if data.get("mode") == "vpn+tor" else "dns"))
        if role == "exit":
            tor = "VERIFIED" if up("tor") and data.get("tor_exit_ip") else "FAILED"
            tor_detail = f"traffic exit {data.get('tor_exit_ip') or 'n/a'}"
        else:
            tor = "ACTIVE" if up("tor") else "FAILED"
            tor_detail = "DNS transport only; web traffic exits through the VPN"
        bridges = _int(facts.get("bridges"))
        bridge = ("ACTIVE" if tor != "FAILED" else "FAILED") if bridges else "NOT SUPPORTED"
        katzen = "ACTIVE" if _int(facts.get("katzenpost")) > 0 else "NOT VERIFIED"
        ipv6 = "BLOCKED" if str(facts.get("ipv6")) == "1" else "FAILED"
        dns, dns_detail = self._dns_verdict(data)
        fw = "VERIFIED" if data.get("kill_switch") is True else "FAILED"
        verified = bool(data.get("verified"))
        verification = "VERIFIED" if verified else "NOT VERIFIED"
        same_profile = bool((data.get("verification") or {}).get("same_profile"))
        leak_detail = ("a live probe passed on this boot" if verified else
                       "the verdict belongs to a different profile; re-apply required" if data.get("verification")
                       and not same_profile else
                       "no fresh passing probe for this boot; the computer stays blocked")
        return [
            {"name": "Proton VPN", "status": vpn,
             "detail": (f"endpoint {data.get('endpoint') or 'n/a'}; uplink address {data.get('exit_ip') or 'n/a'}; "
                        f"in-tunnel resolver {str(data.get('tunnel_dns') or 'unknown')}"
                        + (f"; {int(data.get('restarts'))} restart(s) this boot" if _int(data.get("restarts")) else ""))},
            {"name": "Tor", "status": tor, "detail": tor_detail},
            {"name": "Exit hop (proxy)",
             # Running without a free proxy is the designed fallback, not a fault: Tor is the last hop.
             "status": ("FAILED" if str(data.get("exit_hop") or "").lower() != "up" else
                        "VERIFIED" if str(data.get("exit_hop_ip") or "").strip() else "ACTIVE"),
             "detail": (f"the world sees {data.get('exit_hop_ip')}; the last handshake out of the machine "
                        f"is {data.get('exit_kind') or 'tor'} - not the Proton uplink "
                        f"({data.get('vpn_uplink_ip') or data.get('exit_ip') or 'n/a'})"
                        if str(data.get("exit_hop_ip") or "").strip() else
                        "no free exit proxy answers right now: the chain ends at a Tor exit")},
            {"name": "Bridges", "status": bridge,
             "detail": f"{bridges} UseBridges line(s)" if bridges else
                       "no bridge lines supplied (BT_TOR_BRIDGES); obfs4 support is present"},
            {"name": "Katzenpost", "status": katzen,
             "detail": "kpclientd running" if katzen == "ACTIVE" else "kpclientd not running"},
            {"name": "Firewall", "status": fw,
             "detail": "default-deny output policy in the kernel" if fw == "VERIFIED" else "policy missing"},
            {"name": "DNS", "status": dns, "detail": dns_detail},
            {"name": "IPv6", "status": ipv6,
             "detail": "disabled at the kernel" if ipv6 == "BLOCKED" else "not disabled"},
            {"name": "Leak verification", "status": verification, "detail": leak_detail},
        ]

    async def _boot(self, shell: Any) -> str:
        """This start of the machine, so a status file from an earlier one can be told apart."""
        try:
            res = await shell.exec(BOOT_ID_CMD, timeout=20)
            return str(res.get("stdout") or "").strip()
        except Exception:  # noqa: BLE001 - an unreadable boot id must not become a false "active"
            return ""

    def _tor_exit_proof(self, data: Dict[str, Any], mode: str) -> Dict[str, Any]:
        """Did a probe on this boot actually see a Tor exit carrying this machine's traffic?

        ``passed`` alone is not proof. A report written by an older build can pass without ever
        having recorded an exit address, and a report whose numbers were never collected must not
        be promoted to "the exit is Tor" - that is exactly how a Proton-only path would be
        reported as private. So the fields that constitute the proof are named here, and their
        absence is reported as unproven instead of being read as a pass.
        """
        data = data or {}
        tor_ip = str(data.get("tor_exit_ip") or "").strip()
        bypass = str(data.get("proxy_bypass") or "").strip().lower()
        bypass_ip = str(data.get("proxy_bypass_exit_ip") or "").strip()
        confirmed = data.get("tor_confirmed") is True
        # The unproxied path may legitimately end up blocked (nothing leaves at all), but it must
        # never leave by anything other than Tor.
        bypass_ok = bypass in ("tor", "chain", "blocked", "skipped") and (
            bypass not in ("tor", "chain") or bool(bypass_ip))
        if mode != "vpn+tor":
            return {"required": False, "ok": True, "tor_exit_ip": "", "tor_confirmed": None,
                    "proxy_bypass": bypass, "proxy_bypass_exit_ip": bypass_ip, "why": "not a Tor-exit mode"}
        missing = []
        # Two shapes of a last hop are acceptable, and both must be measured: a Tor exit
        # ("IsTor": true) or a proxy in front of Tor, which answers with its own address and is not
        # a Tor node. The one thing that is never acceptable is the Proton uplink itself - the
        # owner's rule - so a proxy exit equal to the uplink is treated as no exit at all.
        kind = str(data.get("exit_kind") or ("tor" if confirmed else "")).strip().lower()
        hop_ip = str(data.get("exit_hop_ip") or "").strip()
        vpn_ip = str(data.get("vpn_exit_ip") or "").strip()
        proxy_ok = bool(kind == "proxy" and hop_ip and (not vpn_ip or hop_ip != vpn_ip))
        if not (confirmed or proxy_ok):
            missing.append("tor_confirmed" if kind != "proxy" else "exit_hop_ip")
        if not tor_ip:
            missing.append("tor_exit_ip")
        if not bypass_ok:
            missing.append("proxy_bypass")
        return {"required": True, "ok": not missing, "tor_exit_ip": tor_ip, "tor_confirmed": confirmed,
                "exit_kind": kind or "unknown", "exit_hop_ip": hop_ip,
                "proxy_bypass": bypass, "proxy_bypass_exit_ip": bypass_ip,
                "why": (f"the probe recorded a {kind or 'last'} exit ({tor_ip or 'n/a'}) that is not the Proton "
                        f"uplink, for both the proxied and the unproxied path" if not missing
                        else "no proof of a last hop that is not the Proton uplink: "
                             + ", ".join(missing) + " missing from the probe")}

    def _verification(self, data: Dict[str, Any], boot: str, profile_sha: str = "",
                      profile_matches: bool = True, mode: str = "") -> Dict[str, Any]:
        """Is there a *fresh, passing* probe for this boot and this profile? The only source of "verified"."""
        at = _int(data.get("at"))
        age = int(time.time()) - at if at else 10 ** 9
        same_boot = bool(boot) and str(data.get("boot_id") or "") == boot
        fresh = 0 <= age < self.verify_ttl
        passed = data.get("passed") is True
        # A changed endpoint, key or mode invalidates the old verdict even on the same boot.
        same_profile = (profile_matches and bool(profile_sha)
                        and str(data.get("profile_sha") or "") == profile_sha)
        # An exit-mode layer has to show the Tor exit, not merely "no failure was recorded".
        exit_proof = self._tor_exit_proof(data, mode or str(data.get("mode") or ""))
        ok = bool(passed and same_boot and fresh and same_profile and exit_proof["ok"])
        return {"ok": ok, "passed": passed, "same_boot": same_boot, "fresh": fresh,
                "same_profile": same_profile, "age_s": age, "at": at,
                "boot_id": str(data.get("boot_id") or ""), "exit_proof": exit_proof,
                "why": ("" if ok else exit_proof["why"] if not exit_proof["ok"] else
                        "the probe is not fresh for this boot and profile")}

    async def status(self, shell: Any) -> Dict[str, Any]:
        # The computer panel decides by "configured" what it says. It was missing here, so a machine
        # with a verified VPN and Tor was shown as having no profile and no network.
        return {**await self._status(shell), "configured": self.configured}

    async def _status(self, shell: Any) -> Dict[str, Any]:
        if shell is None:
            return dict(self._applied)
        data = await self._read_json(shell, "status.json")
        if not data:
            return {"ok": False, "mode": "none", "applied": False, "verified": False, "ready": False,
                    "error": "the privacy layer has not been applied on this computer yet"}
        boot = await self._boot(shell)
        if not boot or str(data.get("boot_id") or "") != boot:
            # The file describes a container that no longer exists. Reporting it as applied is how a
            # resumed sandbox looked protected while every process was gone.
            return {"ok": False, "mode": data.get("mode") or "none", "applied": False, "stale": True,
                    "verified": False, "ready": False, "profile": self.summary(),
                    "reported_boot": str(data.get("boot_id") or ""), "boot_id": boot,
                    "error": "the privacy status is from an earlier boot; the layer must be re-applied"}
        expected_id = self.profile_id() if self.configured else ""
        actual_id = str(data.get("profile_id") or "")
        profile_matches = bool(expected_id) and actual_id == expected_id
        probe = await self._read_json(shell, "verify.json")
        mode = str(data.get("mode") or self.mode)
        verification = self._verification(probe, boot, str(data.get("profile_sha") or ""),
                                          profile_matches, mode)
        data["applied"] = True
        data["boot_id"] = boot
        data["profile"] = self.summary()
        data["verified"] = verification["ok"]
        data["verified_at"] = verification["at"] or _int(data.get("verified_at"))
        # A full leak test takes a minute or more. While it is older than its TTL, the layer is
        # still private only if the sandbox watchdog's own live measurements (tunnel carrying
        # traffic, local DNS, kernel kill switch, direct and IPv6 egress blocked) are fresh for
        # this boot. That extension is explicit in the report; nothing else keeps "ready" alive.
        watchdog = self._watchdog(await self._read_json(shell, "watch.json"), boot)
        extended = bool(verification["passed"] and verification["same_boot"] and verification["same_profile"]
                        and not verification["fresh"] and watchdog["ok"])
        verification["extended_by_watchdog"] = extended
        data["verification"] = verification
        # Who the world actually sees. "exit_ip" has always meant the Proton hop, which is what the
        # machine's *uplink* looks like; calling it the exit made a Tor-exit machine read as a
        # datacenter one in the report. Name the hops explicitly and never present the uplink as
        # the external exit.
        live_tor = str((probe or {}).get("tor_exit_ip") or "").strip()
        uplink = str(data.get("exit_ip") or "").strip()
        if mode == "vpn+tor":
            # tor_exit_ip is what a site sees - the hop's address when the hop is carrying traffic,
            # a Tor exit otherwise - so it is the external exit either way; exit_kind names which.
            external, kind = live_tor, ("tor" if live_tor else "unknown")
            if not live_tor:
                external = str(data.get("tor_exit_ip") or "").strip()
                kind = "tor" if external else "unknown"
            hop_ip = str(data.get("exit_hop_ip") or "").strip()
            if hop_ip and str(data.get("exit_hop_layer") or "") == "proxy":
                external, kind = hop_ip, "proxy"
        else:
            external, kind = uplink, ("vpn" if uplink else "unknown")
        # The hop's own state is cheap to read and moves every minute (the pool fills, entries die),
        # so it is read live instead of trusting a snapshot that may be an hour old. status.json's
        # copy is only used when the live read is unavailable.
        hop_live = await self._hop_state(shell)
        if hop_live:
            data["exit_hop"] = "up" if hop_live.get("up") else "down"
            state = hop_live.get("state") or {}
            current = state.get("current") or {}
            pool = int(state.get("pool") or 0)
            data["exit_hop_pool"] = pool
            if hop_live.get("up") and pool > 0 and str(state.get("exit_layer") or "") == "proxy":
                data["exit_hop_layer"] = "proxy"
                data["exit_hop_ip"] = str(current.get("exit_ip") or data.get("exit_hop_ip") or "").strip()
                if data["exit_hop_ip"]:
                    external, kind = data["exit_hop_ip"], "proxy"
            elif hop_live.get("up"):
                data["exit_hop_layer"] = "none"
                data["exit_hop_ip"] = ""
        data["mode"] = mode
        data["external_exit_ip"] = external
        data["external_exit_kind"] = kind
        data["external_exit_confirmed"] = bool(
            kind in ("tor", "proxy") and verification["exit_proof"]["ok"] and verification["ok"])
        data["vpn_uplink_ip"] = uplink if mode == "vpn+tor" else ""
        data["exit_hop"] = str(data.get("exit_hop") or "down")
        data["exit_hop_ip"] = str(data.get("exit_hop_ip") or "").strip()
        # "proxy" only when the hop itself reported a verified exit proxy behind it; the hop with an
        # empty pool forwards to Tor, and that exit must keep being called a Tor exit.
        data["exit_hop_layer"] = str(data.get("exit_hop_layer") or "none")
        data["exit_path"] = (
            "agent/browser -> Tor -> proxy exit hop -> internet, with Tor riding the Proton "
            "WireGuard tunnel (the Proton address is the uplink, never the exit)"
            if mode == "vpn+tor" and data["exit_hop_ip"] else
            "agent/browser -> Tor -> internet, with Tor riding the Proton WireGuard tunnel "
            "(no proxy exit verified: the last hop is a Tor exit)"
            if mode == "vpn+tor" else
            "agent/browser -> wireproxy -> Proton WireGuard -> internet")
        if live_tor:
            # Prefer what a probe measured on this boot over the snapshot taken at apply time.
            data["tor_exit_ip"] = live_tor
        data["probes"] = {k: (probe or {}).get(k) for k in
                          ("direct_egress", "vpn_exit_ip", "tor_exit_ip", "tor_confirmed",
                           "proxy_bypass", "proxy_bypass_exit_ip", "dns_resolver_ip", "dns_tunneled",
                           "ipv6_egress", "kill_switch", "kill_switch_failover", "webrtc")}
        data["watchdog"] = watchdog
        data["profile_matches"] = profile_matches
        data["ready"] = bool(data.get("ok")) and profile_matches and (verification["ok"] or extended)
        data["tunnel_dns"] = str(data.get("tunnel_dns") or ("up" if watchdog.get("resolver") else "unknown"))
        data["restarts"] = _int(data.get("restarts"))
        try:
            comps = self._components(data, await self._facts(shell))
        except Exception as exc:  # noqa: BLE001 - a report must never look like a failed apply
            comps = []
            data["report_error"] = type(exc).__name__
        data["components"] = comps
        data["findings"] = [f"{c['name']}: {c['status']} - {c['detail']}"
                            for c in comps if c["status"] not in ("VERIFIED", "ACTIVE", "BLOCKED")]
        data["last_verified"] = verification["at"] or data.get("applied_at")
        return data

    def _watchdog(self, data: Dict[str, Any], boot: str) -> Dict[str, Any]:
        """The sandbox watchdog's last leak report, and whether it may stand in for a stale test."""
        at = _int((data or {}).get("at"))
        age = int(time.time()) - at if at else 10 ** 9
        same_boot = bool(boot) and str((data or {}).get("boot_id") or "") == boot
        fresh = 0 <= age <= 120
        # Required for the extension: the tunnel carries traffic, the resolver policy is in force
        # (lookups can only reach the local Tor resolver), the kill switch is in the kernel, and
        # neither direct nor IPv6 egress leaves the machine. A lookup that did not answer this
        # second (dns_resolves) is an availability fact and is reported, not treated as a leak.
        checks = ("tunnel", "dns_local", "kill_switch", "direct_blocked", "v6_blocked")
        ok = bool(data) and same_boot and fresh and all((data or {}).get(k) is True for k in checks)
        return {"ok": ok, "age_s": age, "same_boot": same_boot, "fresh": fresh,
                "tunnel": (data or {}).get("tunnel"), "resolver": (data or {}).get("resolver"),
                "dns_local": (data or {}).get("dns_local"), "dns_resolves": (data or {}).get("dns_resolves"),
                "dns": (data or {}).get("dns_local"), "kill_switch": (data or {}).get("kill_switch"),
                "direct_blocked": (data or {}).get("direct_blocked"),
                "v6_blocked": (data or {}).get("v6_blocked"),
                "restarts": _int((data or {}).get("restarts"))}

    async def policy(self, shell: Any, *, apply: bool = False) -> Dict[str, Any]:
        """The sandbox security policy: applied on every attach, verified on demand.

        ``apply`` is idempotent, so a drifted machine is repaired by asking for the same thing again.
        """
        # Always ship: the machine must run the version the application knows about, which is also
        # how an updated policy reaches a sandbox that was created before the update.
        await self._ship(shell)
        if apply:
            await shell.exec(f"sudo -n bash {self.remote_dir}/policy.sh apply", timeout=240)
        res = await shell.exec(f"bash {self.remote_dir}/policy.sh verify", timeout=120)
        out = str(res.get("stdout") or "").strip()
        try:
            state = json.loads(out.splitlines()[-1]) if out else {}
        except ValueError:
            state = {"raw": out[:400]}
        if not state:
            state = {"raw": out[:400], "stderr": str(res.get("stderr") or "")[:400]}
        state["ok"] = bool(state.get("compliant"))
        state["exit_code"] = res.get("exit_code")
        state["checked_at"] = int(time.time())
        return state

    async def live_exit_ip(self, shell: Any) -> str:
        """The address the world sees *right now*, measured through the chain, not read from a file.

        The stored status is written when the layer is applied or verified, so it is the right source
        for "is this boot protected" and the wrong one for "did the rotation change the address" -
        three rotations in a row reported the same address because nothing had refreshed the file.
        This opens a fresh Tor stream for every call, which is what a rotation has to move.
        """
        # The hop first: with a proxy as the last hop, asking Tor directly measures a *different*
        # layer and would report a rotation that did not happen (measured live: the hop moved
        # 27.112.79.97 -> 118.69.117.165 while this reported two Tor exits).
        cmd = ("curl -s -m 25 --socks5-hostname 127.0.0.1:8120 https://api.ipify.org 2>/dev/null || "
               "curl -s -m 25 -x http://127.0.0.1:8118 https://api.ipify.org 2>/dev/null || "
               "curl -s -m 25 --socks5-hostname 127.0.0.1:9050 https://api.ipify.org 2>/dev/null")
        try:
            res = await shell.exec(cmd, timeout=90)
            return str(res.get("stdout") or "").strip().splitlines()[0].strip() if str(res.get("stdout") or "").strip() else ""
        except Exception:  # noqa: BLE001 - a probe that cannot run reports nothing, never a guess
            return ""

    async def rotate(self, shell: Any, *, reason: str = "") -> Dict[str, Any]:
        """Ask the chain for a new exit and *verify* that the address the world sees changed.

        What can and cannot rotate is stated, not implied. In ``vpn+tor`` the visible address is a
        Tor exit, and one ``SIGNAL NEWNYM`` makes Tor build fresh circuits - a real new address. In
        ``vpn`` the Proton endpoint is a fixed WireGuard peer, so the visible address stays the same
        and "rotated" would be a lie: the reply says ``changed: false`` and why. Rotation never
        re-applies the layer, so the chain cannot be broken by rotating it.
        """
        before_state = await self.status(shell)
        before = (await self.live_exit_ip(shell)) or str(before_state.get("external_exit_ip") or "").strip()
        mode = str(before_state.get("mode") or self.mode)
        started = time.time()
        after_state: Dict[str, Any] = {}
        after = ""
        attempts = 0
        run: Dict[str, Any] = {}
        # One NEWNYM does not always buy a different exit - Tor may hand back the same one, which is
        # what the first live rotation measured (`newnym: true`, same address for 90 s). Ask again,
        # up to three times, and only then report that the address did not change.
        while attempts < 3 and time.time() - started < 180:
            attempts += 1
            run = await self._run(shell, "rotate", timeout=180)
            deadline = time.time() + 45
            while time.time() < deadline:
                after_state = await self.status(shell)
                after = (await self.live_exit_ip(shell)) or str(after_state.get("external_exit_ip") or "").strip()
                if after and after != before:
                    break
                await asyncio.sleep(3)
            if after and after != before:
                break
        changed = bool(before and after and before != after)
        outcome = {
            "ok": bool(run.get("ok")) and bool(after),
            "reason": reason, "mode": mode, "before": before, "after": after, "changed": changed,
            "took_s": round(time.time() - started, 1), "attempts": attempts,
            "verified": bool(after) and bool(after_state.get("verified")),
            "chain_intact": bool(after_state.get("ready")),
            "note": "", "output": str(run.get("output") or "")[-400:],
        }
        if changed:
            outcome["note"] = "a fresh exit answered from the same chain"
        elif mode == "vpn":
            outcome["note"] = ("this mode exits through a fixed WireGuard peer, so its address does not "
                               "rotate; switch to vpn+tor for a rotatable exit")
        else:
            outcome["note"] = (f"{attempts} new-circuit request(s) did not change the exit address; the "
                               "chain was left as it was")
        await self._record_rotation(outcome)
        return outcome

    async def rotation_history(self) -> List[Dict[str, Any]]:
        if self.store is None:
            return []
        try:
            raw = await self.store.get_setting("bt_privacy_rotations")
            rows = json.loads(raw) if raw else []
            return rows if isinstance(rows, list) else []
        except Exception:  # noqa: BLE001 - history is a convenience, never a gate
            return []

    async def _record_rotation(self, outcome: Dict[str, Any]) -> None:
        if self.store is None:
            return
        try:
            rows = await self.rotation_history()
            rows.append({k: outcome.get(k) for k in ("at", "mode", "before", "after", "changed",
                                                     "reason", "verified")} | {"at": int(time.time())})
            await self.store.set_setting("bt_privacy_rotations", json.dumps(rows[-50:]))
        except Exception as exc:  # noqa: BLE001
            log.warning("rotation history not saved: %s", type(exc).__name__)

    async def verify(self, shell: Any) -> Dict[str, Any]:
        """Run the leak probes inside the sandbox and return what they measured.

        ``ok`` is the probe's own verdict, not "a file exists": a report that did not pass is a
        failed gate, and the caller must keep the computer blocked.
        """
        if not self.configured:
            return {"ok": False, "error": "no Proton WireGuard profile configured"}
        res = await self._run(shell, "verify", timeout=900)
        data = await self._read_json(shell, "verify.json")
        if not data:
            return {"ok": False, "error": (res.get("error") or res.get("output") or "verify produced no result")[:300]}
        data["ok"] = data.get("passed") is True
        if not data["ok"]:
            data["error"] = "the leak probe did not pass: " + (str(data.get("failed") or "") or ", ".join(
                f"{k}={v}" for k, v in data.items()
                if k in ("direct_egress", "vpn_exit_ip", "dns_resolver_ip", "ipv6_egress",
                         "kill_switch_failover", "webrtc") and v not in (None, "", "blocked", True, "held")))
        # Network isolation is necessary but not sufficient: a leaked /proc hostname or a removed
        # syscall shim is also a failed gate, even though it does not change the exit IP.
        try:
            policy_state = await self.policy(shell)
        except Exception as exc:  # noqa: BLE001 - an unreadable policy is a failed gate
            policy_state = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        data["policy"] = policy_state
        if data["ok"] and not policy_state.get("ok"):
            drift = policy_state.get("drift") or policy_state.get("error") or "policy verify failed"
            data["ok"] = False
            data["error"] = f"security policy drift: {drift}"
        # A randomized MAC is part of the identity gate. A skipped/reverted change, or the gVisor
        # default address, means the machine still presents the host's stable link identity.
        identity = await self._read_json(shell, "identity.json")
        mac = str((identity or {}).get("mac") or "").lower()
        mac_state = str((identity or {}).get("mac_state") or "").lower()
        randomized = mac.startswith("02:") and mac != "02:00:00:00:00:01" and (
            mac_state.startswith("02:") or mac_state.startswith("kept: randomized"))
        data["identity"] = {"mac": mac, "mac_state": mac_state, "randomized": randomized}
        # The identity gate exists to stop the machine presenting the host's stable link address.
        # Where the platform gives the shell no interface to rename at all, that address is not
        # presented either - there is nothing to change and nothing to leak. That case is reported
        # as a limitation; a refusal or a revert on a *visible* interface stays a failed gate.
        withheld = mac_state.startswith("skipped: no interface")
        if withheld:
            data.setdefault("warnings", []).append(
                "MAC randomization is not available on this platform: the shell sees no network "
                "interface to rename. Traffic still exits through Tor; the link address is not "
                "changed for this boot.")
            data["identity"]["limitation"] = "mac randomization unavailable (no interface visible)"
        if data["ok"] and not randomized and not withheld:
            data["ok"] = False
            data["error"] = "the network interface MAC was not randomized for this boot"
        return data

    async def set_mode(self, shell: Any, mode: str) -> Dict[str, Any]:
        """Change the mode and re-verify; never beside another apply or verification."""
        async with self._lock:
            return await self._set_mode(shell, mode)

    async def _set_mode(self, shell: Any, mode: str) -> Dict[str, Any]:
        if mode not in MODES:
            raise PrivacyError("bad_mode", f"mode must be one of {', '.join(MODES)}")
        self.mode = mode
        if not self.configured:
            return {"ok": False, "mode": mode, "error": "no Proton WireGuard profile configured"}
        await self._ship(shell)
        await self._run(shell, "mode", mode, timeout=420)
        # A mode change restarts the path, so the old verification no longer describes it.
        verification = await self.verify(shell)
        state = await self.status(shell)
        state["verified"] = bool(verification.get("ok"))
        state["ready"] = bool(state.get("ready")) and state["verified"]
        if not state["ready"]:
            state["error"] = verification.get("error") or "the new mode did not pass verification"
        return state

    async def off(self, shell: Any) -> Dict[str, Any]:
        """Turn the optional privacy layer off without requiring a configured VPN profile.

        A direct-mode sandbox can be brand new and have no privacy scripts yet. Ship just the
        lifecycle script in that case; the full profile is not needed to remove a stale kill
        switch, DNS override or installer proxy. The script itself is the same one used by the
        protected path, so both modes have identical cleanup behavior.
        """
        if shell is None:
            return {"ok": False, "stopped": False, "error": "not attached"}
        # Serialize cleanup with apply/mode changes. Otherwise an in-flight protected apply can
        # reinstall the kill switch immediately after off() has removed it.
        async with self._lock:
            try:
                script = (ASSET_DIR / "privacy.sh").read_text()
                remote = await self._remote_digests(shell, ("privacy.sh",))
                if remote.get("privacy.sh") != hashlib.sha256(script.encode()).hexdigest():
                    await self._put(shell, f"{self.remote_dir}/privacy.sh", script, mode=0o755)
                res = await self._run(shell, "off", timeout=120)
                return {"ok": res["ok"], "stopped": res["ok"], "output": res.get("output") or "",
                        "error": res.get("error") or ""}
            except Exception as exc:  # noqa: BLE001 - the caller reports a cleanup failure, not a crash
                return {"ok": False, "stopped": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    async def quarantine(self, shell: Any) -> Dict[str, Any]:
        """Emergency fail-closed: default-deny output and no resolver on the sandbox.

        Used when the gate cannot be restored. It deliberately does not rely on the tunnel: the
        machine loses all egress except WireGuard packets to the configured endpoint.
        """
        if shell is None:
            return {"ok": False, "error": "not attached"}
        res = await self._run(shell, "quarantine", timeout=120)
        return {"ok": res["ok"], "detail": (res.get("output") or "")[:200]}

    async def curl_proxy(self, shell: Any) -> str:
        """The proxy arguments a fetch must use so it cannot bypass the layer."""
        if shell is None or not self.configured:
            return ""
        state = await self.status(shell)
        if not state.get("applied"):
            return ""
        mode = str(state.get("mode") or self.mode)
        if mode == "vpn+tor" and state.get("tor") == "up":
            return "--socks5-hostname 127.0.0.1:9050"
        return "--socks5-hostname 127.0.0.1:25344"

    @staticmethod
    def env_prefix() -> str:
        """Shell prefix that puts the agent's own commands behind the layer.

        Every exec runs through this, so ``curl``/``pip``/``git``/``npm`` in the sandbox use the
        tunnel without the agent having to remember a flag.

        Measured live, twice: a sandbox came back with the layer's processes gone while the proxy
        file was still on disk, so every command ran with ``HTTP_PROXY=http://127.0.0.1:8118``
        pointing at nothing. curl answered *exit 6 - couldn't resolve host / proxy failure*, DNS
        answered *network unreachable*, and the agent reported "the sandbox has no internet". The
        proxies are only exported when the chain answers; otherwise the command is told what is
        wrong, by name, so a failure is never mistaken for the network being down.

        ``.`` is a POSIX *special builtin*: sourcing a file that does not exist makes a
        non-interactive shell exit immediately (status 2) before anything else runs, and the
        ``2>/dev/null`` that hid the message made that look like a dead sandbox. The file is only
        sourced after a readability test, inside the branch that already proved the proxy is up.
        """
        # The port is the one proxy.env names (vpn mode has no 8118), and a proxy that is being
        # restarted gets three seconds. The explanation is printed only when the command fails: it
        # used to be appended to the output of every command, and a file transfer that read the
        # command's last line as a number broke on it.
        #
        # /dev/tcp belongs to bash. The sandbox runs commands with /bin/sh, which has no such file, so
        # the test failed on a healthy chain: every command lost three seconds and its proxy, and each
        # one that failed for any reason was told that the privacy chain is down.
        return ("_bt_up() { bash -c \"exec 3<>/dev/tcp/127.0.0.1/$1\" 2>/dev/null; }; "
                "_bt_wait() { [ -r /workspace/privacy/proxy.env ] || return 1; "
                "_bt_p=$(sed -n 's|^export HTTP_PROXY=http://127.0.0.1:||p' /workspace/privacy/proxy.env | head -1); "
                "for _bt_i in 1 2 3 4 5 6; do "
                "_bt_up ${_bt_p:-8118} && return 0; sleep 0.5; done; return 1; }; "
                "if _bt_up 8118 || _bt_wait; then "
                "[ -r /workspace/privacy/proxy.env ] && set -a && . /workspace/privacy/proxy.env && set +a; "
                "else trap '[ $? -eq 0 ] || echo \"[blackthorn] the privacy chain is down: its local proxy is not "
                "listening, so no proxy was exported. If this command needed the internet, that is why it "
                "failed; the chain is repaired automatically, so try again in a minute.\" >&2' EXIT; fi; "
                # The uname shim is exported here rather than in proxy.env: it belongs to the identity
                # policy, not the network path, and a machine without a compiler simply has no file.
                "[ -r /workspace/privacy/identity.env ] && . /workspace/privacy/identity.env; "
                # Generic HOSTNAME and user agent for every child process (identity.sh writes it).
                "[ -r /workspace/privacy/env.scrub ] && . /workspace/privacy/env.scrub; ")

    @staticmethod
    def offline_prefix(reason: str = "") -> str:
        """The prefix for a command that runs while the gate is closed, in a namespace with no network.

        The ordinary prefix tests a loopback port, and an empty namespace has no loopback: it blamed
        the chain for being down when it was the gate that was closed.
        """
        why = re.sub(r"[^A-Za-z0-9 .,:;()/_-]", "", str(reason or "not verified"))[:160]
        return ("trap '[ $? -eq 0 ] || echo \"[blackthorn] this command ran without a network: external "
                f"access is closed while the privacy layer is re-verified ({why}). Local work is not "
                "affected; retry in a minute.\" >&2' EXIT; "
                "[ -r /workspace/privacy/identity.env ] && . /workspace/privacy/identity.env; "
                "[ -r /workspace/privacy/env.scrub ] && . /workspace/privacy/env.scrub; ")
